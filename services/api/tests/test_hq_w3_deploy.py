"""W3 (HQ foundation deploy): the HQ-only public ingress guard (app/hq/ingress.py) and the owner CLI (app/hq/owner_call.py)."""
from __future__ import annotations

import json
import urllib.parse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.hq import ingress, owner_call
from tests.hq_support import *  # noqa: F403
from tests.hq_support import OWNER_ACCOUNT, P, SVC_SECRET

PRIVATE = {"host": "safwan-api.railway.internal:8000"}


def _guarded() -> TestClient:
    a = FastAPI()

    @a.get("/health")
    def health():
        return {"status": "ok"}

    @a.get("/docs-like")
    def docs():
        return {"x": 1}

    @a.post("/internal/v1/basht/chat")
    def chat():
        return {"chat": True}

    @a.post("/internal/v1/hq/agents")
    def hq_agents():
        return {"hq": True}

    a.add_middleware(ingress.HQPublicIngressMiddleware)
    return TestClient(a)


# ── ingress guard ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_mode_is_off_unless_exactly_hq_only(monkeypatch):
    monkeypatch.delenv(ingress.FLAG, raising=False)
    assert ingress.mode() is None
    for off in ("", "0", "off", "false", "no", "unguarded", " Unguarded "):
        monkeypatch.setenv(ingress.FLAG, off)
        assert ingress.mode() is None
    monkeypatch.setenv(ingress.FLAG, "HQ-Only")
    assert ingress.mode() == "hq-only"
    for typo in ("all", "hq_only", "hqonly", "all-public", "on", "1", "true"):
        monkeypatch.setenv(ingress.FLAG, typo)
        with pytest.raises(RuntimeError):                 # a typo fails the start, never silently opens or closes routes
            ingress.mode()


_EXPOSURE = ("RAILWAY_PUBLIC_DOMAIN", "RAILWAY_TCP_PROXY_DOMAIN", "RAILWAY_TCP_PROXY_PORT", "HQ_CONTROL_PLANE_ENABLED", ingress.FLAG)


@pytest.mark.parametrize("env,expect", [
    ({}, None),                                                                          # today's private deploy: unchanged
    ({ingress.FLAG: "off"}, None),
    ({ingress.FLAG: "hq-only"}, "hq-only"),
    ({"RAILWAY_PUBLIC_DOMAIN": "x.up.railway.app", ingress.FLAG: "hq-only"}, "hq-only"),
    ({"RAILWAY_PUBLIC_DOMAIN": "x.up.railway.app", "HQ_CONTROL_PLANE_ENABLED": "1", ingress.FLAG: "hq-only"}, "hq-only"),
    ({"HQ_CONTROL_PLANE_ENABLED": "1", ingress.FLAG: "hq-only"}, "hq-only"),
    ({"HQ_CONTROL_PLANE_ENABLED": "1", ingress.FLAG: "unguarded"}, None),               # the explicit, loud opt-out
    ({"RAILWAY_PUBLIC_DOMAIN": "x.up.railway.app"}, "RAILWAY_PUBLIC_DOMAIN"),           # finding 1: public domain, no guard
    ({"RAILWAY_PUBLIC_DOMAIN": "x.up.railway.app", ingress.FLAG: "0"}, "RAILWAY_PUBLIC_DOMAIN"),
    ({"RAILWAY_PUBLIC_DOMAIN": "x.up.railway.app", ingress.FLAG: "unguarded"}, "RAILWAY_PUBLIC_DOMAIN"),
    ({"RAILWAY_PUBLIC_DOMAIN": "x.up.railway.app", ingress.FLAG: "hq_only"}, ingress.FLAG),   # typo: still fails closed
    ({"HQ_CONTROL_PLANE_ENABLED": "1"}, ingress.FLAG),                                   # HQ on, flag absent
    ({"HQ_CONTROL_PLANE_ENABLED": "1", ingress.FLAG: "off"}, ingress.FLAG),
    ({"RAILWAY_TCP_PROXY_DOMAIN": "x.proxy.rlwy.net", ingress.FLAG: "hq-only"}, "RAILWAY_TCP_PROXY_DOMAIN"),
    ({"RAILWAY_TCP_PROXY_PORT": "12345"}, "RAILWAY_TCP_PROXY_PORT"),
])
def test_startup_refuses_a_public_service_without_the_guard(monkeypatch, env, expect):
    for k in _EXPOSURE:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if expect in (None, "hq-only"):
        assert ingress.startup_mode() == expect
    else:
        with pytest.raises(RuntimeError) as e:
            ingress.startup_mode()
        assert expect in str(e.value) and "x.up.railway.app" not in str(e.value) and "rlwy.net" not in str(e.value)


def test_private_network_requests_reach_every_route():
    c = _guarded()
    assert c.get("/docs-like", headers=PRIVATE).status_code == 200
    assert c.post("/internal/v1/basht/chat", headers=PRIVATE).status_code == 200
    assert c.post("/internal/v1/hq/agents", headers=PRIVATE).status_code == 200


@pytest.mark.parametrize("headers", [
    {},                                                                            # TestClient's own Host: testserver
    {"host": "safwan-api-production.up.railway.app"},                              # the public domain
    {"host": "safwan-api.railway.internal", "x-forwarded-for": "203.0.113.9"},     # forged Host through the edge
    {"host": "safwan-api.railway.internal:8000", "x-railway-edge": "railway/europe-west4"},
    {"host": "safwan-api.railway.internal", "X-Real-IP": "203.0.113.9"},
    {"host": ".railway.internal"},
    {"host": "evil.railway.internal.example.com"},
])
def test_public_requests_reach_only_hq_and_health(headers):
    c = _guarded()
    assert c.get("/docs-like", headers=headers).status_code == 404
    r = c.post("/internal/v1/basht/chat", headers=headers)
    unknown = c.get("/definitely-not-a-route", headers=PRIVATE)                    # the framework's own unknown-route answer
    assert r.status_code == 404 and (r.content, r.headers["content-type"]) == (unknown.content, unknown.headers["content-type"])
    assert r.headers["content-length"] == unknown.headers["content-length"]
    assert c.head("/health", headers=headers).status_code in (200, 405)            # passed by the guard (the toy app has no HEAD)
    assert c.post("/internal/v1/hq/agents", headers=headers).status_code == 200
    assert c.get("/health", headers=headers).status_code == 200
    assert c.post("/health", headers=headers).status_code == 404
    assert c.get("/internal/v1/hq", headers=headers).status_code == 404          # the prefix itself is not a route
    assert c.post("/internal/v1/hq/../basht/chat", headers=headers).status_code == 404
    assert c.post("/internal/v1/hq/%2e%2e/basht/chat", headers=headers).status_code == 404


_MAIN_PROBE = """
import json
from fastapi.testclient import TestClient
from app.hq.ingress import HQPreAuthMiddleware, HQPublicIngressMiddleware
from app.main import app
c = TestClient(app)
priv = {"host": "safwan-api.railway.internal:8000"}
print(json.dumps({"installed": [m.cls is HQPublicIngressMiddleware for m in app.user_middleware],
                  "preauth": [m.cls is HQPreAuthMiddleware for m in app.user_middleware],
                  "health": c.get("/health").status_code, "head": c.head("/health").status_code,
                  "head_body": len(c.head("/health").content), "openapi": c.get("/openapi.json").status_code,
                  "docs": c.get("/docs").status_code, "redoc_private": c.get("/redoc", headers=priv).status_code,
                  "docs_private": c.get("/docs", headers=priv).status_code,
                  "openapi_private": c.get("/openapi.json", headers=priv).status_code}))
"""


def _run_main(extra: dict, drop=()):
    """app.main builds a process-wide registry, so each variant is imported in its own interpreter."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {k: v for k, v in os.environ.items() if k not in (*_EXPOSURE, *drop)}
    env.update(extra)
    return subprocess.run([sys.executable, "-c", _MAIN_PROBE], capture_output=True, text=True, env=env, timeout=60,
                          cwd=Path(__file__).resolve().parents[1])


@pytest.mark.parametrize("flag", [None, "hq-only"])
def test_main_installs_the_guard_only_when_asked(flag):
    out = _run_main({ingress.FLAG: flag} if flag else {})
    assert out.returncode == 0, out.stderr[-2000:]
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r["health"] == 200 and r["openapi_private"] == 200 and r["head"] == 200 and r["head_body"] == 0
    assert True not in r["preauth"]                                                    # HQ off: no HQ gate either
    if flag:
        assert r["installed"][0] is True and r["installed"].count(True) == 1          # outermost, once
        assert (r["openapi"], r["docs"]) == (404, 404)
    else:
        assert True not in r["installed"]
        assert (r["openapi"], r["docs"]) == (200, 200)                               # unchanged without the flag (test env)


def test_main_never_serves_docs_in_production():
    out = _run_main({"APP_ENV": "production"})
    assert out.returncode == 0, out.stderr[-2000:]
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert (r["openapi_private"], r["docs_private"], r["redoc_private"], r["openapi"], r["docs"]) == (404,) * 5
    assert r["health"] == 200


def test_main_with_hq_on_installs_the_pre_auth_gate_inside_the_guard():
    out = _run_main({ingress.FLAG: "hq-only", "HQ_CONTROL_PLANE_ENABLED": "1"})
    assert out.returncode == 0, out.stderr[-2000:]
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r["installed"][0] is True and r["preauth"][1] is True and r["preauth"].count(True) == 1


@pytest.mark.parametrize("extra,name", [
    ({"RAILWAY_PUBLIC_DOMAIN": "safwan-api-production.up.railway.app"}, "RAILWAY_PUBLIC_DOMAIN"),
    ({"RAILWAY_PUBLIC_DOMAIN": "safwan-api-production.up.railway.app", ingress.FLAG: "false"}, "RAILWAY_PUBLIC_DOMAIN"),
    ({"HQ_CONTROL_PLANE_ENABLED": "1"}, ingress.FLAG),
    ({ingress.FLAG: "hq-onyl"}, ingress.FLAG),
    ({"RAILWAY_TCP_PROXY_PORT": "31337", ingress.FLAG: "hq-only"}, "RAILWAY_TCP_PROXY_PORT"),
])
def test_main_refuses_to_start_when_exposed_without_the_guard(extra, name):
    out = _run_main({**extra, "SERVICE_AUTH_SECRET": SVC_SECRET})
    assert out.returncode != 0 and "RuntimeError" in out.stderr and name in out.stderr
    assert SVC_SECRET not in out.stderr + out.stdout and "up.railway.app" not in out.stderr.splitlines()[-1]


# ── owner CLI ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
BASE = "http://safwan-api.railway.internal:8000" + P


def _sender(hq):
    def send(method, url, headers, body):
        path = urllib.parse.urlsplit(url).path
        r = hq.c.request(method, path, content=body, headers=headers)
        return r.status_code, r.content
    return send


def _env(monkeypatch, base=BASE, secret=SVC_SECRET, account=str(OWNER_ACCOUNT)):
    monkeypatch.setenv("HQ_CP_URL", base)
    monkeypatch.setenv("SERVICE_AUTH_SECRET", secret)
    monkeypatch.setenv("HQ_OWNER_ACCOUNT_ID", account)


def test_owner_get_is_signed_as_the_owner(hq, monkeypatch):
    _env(monkeypatch)
    lines = []
    assert owner_call.main(["get", "/agents"], send=_sender(hq), out=lines.append) == 0
    body = json.loads(lines[-1])
    assert body["status"] == 200 and any(a["agent_id"] == "mizan" for a in body["body"]["agents"])
    assert SVC_SECRET not in "".join(lines)
    # wrong key -> refused by the control plane (401). (The CLI reads SERVICE_AUTH_SECRET like the API in this one process, so the
    # wrong key goes straight to the client here.)
    bad = owner_call.OwnerClient(BASE, b"not-the-owner-key-0123456789abcdef-0123456789", str(OWNER_ACCOUNT), _sender(hq))
    assert bad.call("GET", "/agents")[0] == 401


def test_owner_import_is_idempotent_and_stops_at_a_refused_batch(hq, owner_sql, monkeypatch, tmp_path):
    _env(monkeypatch)
    rec = lambda k, body: {"seed_key": k, "version": 1, "scope_kind": "global", "domain": "tax.vat", "title": k, "body": body,
                           "source": "zatca.gov.sa", "confidence": "high", "sensitivity": "public"}
    (tmp_path / "batch_001.json").write_text(json.dumps({"label": "b1", "records": [rec("vat-rate", "The standard VAT rate is 15%.")]}))
    (tmp_path / "batch_002.json").write_text(json.dumps({"label": "b2", "records": [rec("vat-reg", "Registration threshold.")]}))
    (tmp_path / "manifest.json").write_text("{}")                                    # not a batch: ignored
    out = []
    assert owner_call.main(["import-knowledge", str(tmp_path)], send=_sender(hq), out=out.append) == 0
    assert json.loads(out[-1])["total"] == {"batches": 2, "records": 2, "inserted": 2, "unchanged": 0, "retired": 0}
    out.clear()
    assert owner_call.main(["import-knowledge", str(tmp_path)], send=_sender(hq), out=out.append) == 0   # re-run: unchanged
    assert json.loads(out[-1])["total"]["unchanged"] == 2
    assert owner_sql.execute("SELECT count(*) FROM hq.knowledge_records").fetchone()[0] == 2
    # a batch with a Saudi IBAN shape in a global record is refused whole; the run stops there and the value is never printed
    iban = "SA03 8000 0000 6080 1016 7519"
    (tmp_path / "batch_003.json").write_text(json.dumps({"label": "b3", "records": [rec("leak", "pay to " + iban)]}))
    (tmp_path / "batch_004.json").write_text(json.dumps({"label": "b4", "records": [rec("later", "never sent")]}))
    out.clear()
    assert owner_call.main(["import-knowledge", str(tmp_path)], send=_sender(hq), out=out.append) == 3
    last = json.loads(out[-1])
    assert last["batch"] == "batch_003.json" and last["code"] == "knowledge_leak_detected" and iban not in "".join(out)
    assert owner_sql.execute("SELECT count(*) FROM hq.knowledge_records WHERE seed_key IN ('leak', 'later')").fetchone()[0] == 0


@pytest.mark.parametrize("base,account,secret", [
    ("", str(OWNER_ACCOUNT), SVC_SECRET),
    (BASE, "not-a-uuid", SVC_SECRET),
    (BASE, "00000000-0000-0000-0000-000000000000", SVC_SECRET),
    (BASE, str(OWNER_ACCOUNT), "short"),
    ("http://safwan-api-production.up.railway.app/internal/v1/hq", str(OWNER_ACCOUNT), SVC_SECRET),   # public over plain http
    ("https://user:pw@example.com/internal/v1/hq", str(OWNER_ACCOUNT), SVC_SECRET),
    ("https://example.com/internal/v1", str(OWNER_ACCOUNT), SVC_SECRET),
])
def test_owner_cli_refuses_bad_configuration(monkeypatch, base, account, secret):
    _env(monkeypatch, base=base, account=account, secret=secret)
    sent = []
    assert owner_call.main(["get", "/agents"], send=lambda *a: sent.append(a) or (200, b"{}"), out=lambda s: None) == 2
    assert sent == []


# ── unrendered Railway templates are never keys ────────────────────────────────────────────────────────────────────────────
TEMPLATE_VALUES = ['${{ secret(64, "abcdef0123456789") }}', '${{safwan-api.HQ_DISPATCHER_SECRET}}', "${HQ_BROKER_SECRET_FROM_SOMEWHERE}"]


@pytest.mark.parametrize("value", TEMPLATE_VALUES)
def test_a_template_literal_is_not_a_key(hq, monkeypatch, value):
    from app.hq import auth, dispatch_sweep
    from tests.hq_support import TDA_SECRET

    assert len(value.encode()) >= 32 or value.startswith("${H")
    monkeypatch.setenv("HQ_DISPATCHER_SECRET", value.ljust(40, "x") if not value.endswith("}") else value + "x" * 8)
    assert hq.dispatcher(f"{P}/tasks/dispatch", {"limit": 1}, secret=value).status_code == 503
    monkeypatch.setenv("HQ_GATEWAY_TDA_SECRET", value + "0" * 8)
    r = hq.agent("main", f"{P}/budget/check", {"agent_id": "main"}, secret=value + "0" * 8)
    assert r.status_code == 503 and r.json()["detail"]["code"] != "ok"
    monkeypatch.setenv("HQ_GATEWAY_TDA_SECRET", TDA_SECRET)
    assert auth.looks_unrendered(value) and not auth.looks_unrendered(TDA_SECRET)
    # the two CLIs refuse to start with one
    monkeypatch.setenv("HQ_CP_URL", BASE)
    monkeypatch.setenv("HQ_DISPATCHER_SECRET", value + "0" * 32)
    assert dispatch_sweep.main([]) == 2
    _env(monkeypatch, secret=value + "0" * 32)
    assert owner_call.main(["get", "/agents"], send=lambda *a: (200, b"{}"), out=lambda s: None) == 2


# ── review finding 2/3: an unrendered template is never a key, the owner's SERVICE_AUTH_SECRET included ─────────────────────
OWNER_LITERAL = '${{ secret(64, "abcdef0123456789") }}'                    # 37 bytes: long enough for the length check


@pytest.mark.parametrize("value,flagged", [
    ("${{ secret(64) }}", True), ("${{safwan-api.SERVICE_AUTH_SECRET}}", True), ("${VAR_NAME_THAT_IS_LONG_ENOUGH_XX}", True),
    ('  ${ secret(64, "abcdef0123456789") }', True),                       # leading whitespace, single brace
    ("$SERVICE_AUTH_SECRET_PREVIOUS_ABCDEFG", True),                       # bare $VAR
    ("prefix-0123456789abcdef-$HQ_SECRET-0123456789", True),               # $VAR inside
    ("{{ .Values.hqGatewaySecretTdAxxxxxxxx }}", True),                    # helm / jinja
    ("<%= ENV['HQ_GATEWAY_SECRET_TD_A'] %>xxxxxx", True),                  # erb
    ("%HQ_GATEWAY_SECRET_TD_A_PREVIOUS_ABCD%", True),                       # windows
    ("0123456789abcdef-%HQ_GATEWAY_SECRET%-0123456789", True),
    ("p@ss}}w0rd-random-symbols-from-a-generator!", True),                 # documented: a symbol secret with }} is refused (safe)
    ("0123456789abcdef" * 4, False),                                       # hex
    ("Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cXV4Zm9vYmFy", False),                   # base64
    ("Zm9vYmFy+mF6cXV4/m9vYmFyYmF6cXV4Zm9vYmFy==", False),
    ("abc_DEF-0123456789abcdef0123456789abcdef", False),                   # base64url
    ("p@ss-w0rd-random-symbols-from-a-generator!#&*", False),
])
def test_looks_unrendered_forms(value, flagged):
    from app.hq.auth import looks_unrendered as from_hq
    from app.service_auth import looks_unrendered

    assert looks_unrendered(value) is flagged and from_hq(value) is flagged and looks_unrendered(value.encode()) is flagged


@pytest.mark.parametrize("slot", ["SERVICE_AUTH_SECRET", "SERVICE_AUTH_SECRET_PREVIOUS"])
def test_an_unrendered_owner_key_is_not_a_key(hq, monkeypatch, caplog, slot):
    """Probe owner_literal_probe.py: the literal used to authenticate forged OWNER calls on /internal/v1/hq/*."""
    from app.hq.owner_call import signed_headers

    monkeypatch.setenv(slot, OWNER_LITERAL)
    if slot == "SERVICE_AUTH_SECRET":
        monkeypatch.setenv("SERVICE_AUTH_SECRET_PREVIOUS", SVC_SECRET)       # a good previous key does not rescue it
    h = signed_headers(OWNER_LITERAL.encode(), str(OWNER_ACCOUNT), "GET", f"{P}/agents", b"")
    with caplog.at_level("ERROR"):
        r = hq.c.get(f"{P}/agents", headers=h)
    assert r.status_code == 503 and r.json() == {"detail": {"code": "service_auth_unconfigured"}}
    assert slot in caplog.text and OWNER_LITERAL not in caplog.text and "abcdef0123456789" not in caplog.text
    # the real key is refused too while either slot holds a template (fail closed, loud)
    assert hq.owner(f"{P}/agents", method="GET").status_code == 503


def test_bff_flow_still_works_with_rendered_keys(hq, monkeypatch):
    monkeypatch.setenv("SERVICE_AUTH_SECRET_PREVIOUS", "f" * 64)
    assert hq.owner(f"{P}/agents", method="GET").status_code == 200


def test_an_unrendered_owner_key_is_refused_on_the_bff_routes_too(monkeypatch):
    from app.config import get_settings
    from app.service_auth import _secrets

    monkeypatch.setenv("SERVICE_AUTH_SECRET", OWNER_LITERAL)
    assert _secrets(get_settings()) == []
    monkeypatch.setenv("SERVICE_AUTH_SECRET", "e" * 64)
    monkeypatch.setenv("SERVICE_AUTH_SECRET_PREVIOUS", "$SERVICE_AUTH_SECRET_PREVIOUS_ABCDEFGHIJ")
    assert _secrets(get_settings()) == []


# ── review finding 4: unsigned callers get one uniform 401 before any body parsing or routing ─────────────────────────────
DENIED = {"detail": {"code": "service_auth_failed"}}
PUB = {"host": "safwan-api-production.up.railway.app", "x-real-ip": "203.0.113.9"}


@pytest.fixture
def gated(hq):
    """The HQ router behind the pre-auth gate and the public guard, in app.main's order."""
    from app.body_limit import BodyLimitMiddleware
    from tests.hq_support import HQClient, make_app

    a = make_app()
    a.add_middleware(BodyLimitMiddleware, limits=[("/internal/", 1_048_576)])
    a.add_middleware(ingress.HQPreAuthMiddleware)
    a.add_middleware(ingress.HQPublicIngressMiddleware)
    return HQClient(TestClient(a))


@pytest.mark.parametrize("body,method,path", [
    (b"{", "POST", "/agents/readiness"),                                        # was 422
    (b"[" * 50000 + b"]" * 50000, "POST", "/agents/readiness"),                  # was 400 (parse error) before auth
    (b'"' + b"a" * (1024 * 1024 - 3) + b'"', "POST", "/agents/readiness"),       # 1 MiB never parsed
    (b'{"zz":1}', "POST", "/agents/readiness"),
    (b"", "GET", "/agents"),
    (b"", "DELETE", "/agents"),                                                  # was 405
    (b"", "GET", "/nonexistent"),                                                # was 404
    (b"{}", "POST", "/nonexistent"),
])
def test_unsigned_hq_requests_are_one_uniform_401(gated, body, method, path):
    for headers in (PUB, PRIVATE):
        r = gated.c.request(method, P + path, content=body, headers={**headers, "content-type": "application/json"})
        assert (r.status_code, r.json()) == (401, DENIED), (method, path, r.status_code, r.text[:200])


def _gw_headers(ts=None, **over):
    import secrets as _s
    import time as _t

    h = {"x-hq-gw": "TD-A", "x-hq-agent": "main", "x-hq-ts": str(ts or int(_t.time())), "x-hq-nonce": _s.token_urlsafe(24),
         "x-hq-sig": "0" * 64}
    h.update(over)
    return {k: v for k, v in h.items() if v is not None}


@pytest.mark.parametrize("over", [
    {"x-hq-sig": None}, {"x-hq-sig": "XYZ"}, {"x-hq-gw": "TD-C"}, {"x-hq-agent": "Main!"}, {"x-hq-nonce": "short"},
    {"x-hq-ts": "1"},                                                          # outside the window
    {"x-svc-ts": "1"},                                                         # mixed principals
])
def test_malformed_or_stale_signature_headers_are_401_before_the_body(gated, over):
    r = gated.c.post(f"{P}/agents/readiness", content=b"{", headers={**PUB, **_gw_headers(**over), "content-type": "application/json"})
    assert (r.status_code, r.json()) == (401, DENIED)


def test_owner_headers_need_the_signed_account(gated):
    import secrets as _s
    import time as _t

    h = {"x-svc-ts": str(int(_t.time())), "x-svc-nonce": _s.token_urlsafe(24), "x-svc-sig": "0" * 64}
    for acct in (None, "not-a-uuid", "00000000-0000-0000-0000-000000000000"):
        hh = {**PUB, **h, **({"x-svc-acct": acct} if acct else {})}
        assert (gated.c.get(f"{P}/agents", headers=hh).status_code, gated.c.get(f"{P}/agents", headers=hh).json()) == (401, DENIED)


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/nonexistent", b""), ("DELETE", "/agents", b""), ("POST", "/agents/readiness", b"{"),
    ("POST", "/agents/readiness", b'{"zz":1}'),
])
def test_forged_well_formed_headers_cannot_enumerate_routes(gated, method, path, body):
    """Headers that only LOOK right reach the router, but a 404/405/422/400 before a verified signature is the same 401."""
    r = gated.c.request(method, P + path, content=body, headers={**PUB, **_gw_headers(), "content-type": "application/json"})
    assert (r.status_code, r.json()) == (401, DENIED)


@pytest.mark.parametrize("method,path", [
    ("GET", "/agents/"), ("GET", "/agents//"), ("POST", "/agents/readiness/"), ("GET", "/nonexistent/"), ("GET", "/nonexistent"),
])
def test_trailing_slash_redirects_cannot_enumerate_routes(gated, method, path):
    """Codex P2 on 1d9e541: Starlette's redirect_slashes answered 307 for a REAL route with a slash and 401 for an unknown one."""
    for headers in (PUB, PRIVATE):
        r = gated.c.request(method, P + path, headers={**headers, **_gw_headers()}, follow_redirects=False)
        assert (r.status_code, r.json()) == (401, DENIED), (method, path, r.status_code)
        assert "location" not in r.headers


def test_signed_slash_variant_is_the_uniform_401_and_the_real_route_still_works(gated):
    from tests.hq_support import ok

    assert ok(gated.owner(f"{P}/agents", method="GET"))["agents"]
    r = gated.c.request("GET", f"{P}/agents/", follow_redirects=False,
                        headers=__import__("app.hq.owner_call", fromlist=["signed_headers"]).signed_headers(
                            SVC_SECRET.encode(), str(OWNER_ACCOUNT), "GET", f"{P}/agents/", b""))
    assert (r.status_code, r.json()) == (401, DENIED) and "location" not in r.headers   # no route ran: nothing was verified


def test_redirect_slashes_is_unchanged_outside_hq():
    from tests.hq_support import make_app

    a = make_app()

    @a.get("/internal/v1/basht/x")
    def x():
        return {}

    a.add_middleware(ingress.HQPreAuthMiddleware)
    r = TestClient(a).get("/internal/v1/basht/x/", headers=PRIVATE, follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"].endswith("/internal/v1/basht/x")


def test_signed_callers_still_see_real_answers_through_both_layers(gated):
    from tests.hq_support import ok

    assert ok(gated.owner(f"{P}/agents", method="GET"))["agents"]
    gated.c.headers.update(PUB)                                                  # now as an internet client through the edge
    assert ok(gated.agent("main", f"{P}/budget/check", {"agent_id": "main"}, auto_session=False))
    # a verified signature still gets the framework's validation answer (callers need it), and the real 404 / 405
    assert gated.owner(f"{P}/agents/readiness", {"zz": 1}).status_code == 422
    assert gated.owner(f"{P}/nonexistent", {}).json() == DENIED                  # no route = no signature verified -> 401
    # replay of a captured, valid gateway request: refused by the nonce store
    import secrets as _s
    import time as _t

    from app.hq.auth import gw_sign
    from tests.hq_support import TDA_SECRET

    ts, nonce, raw = int(_t.time()), _s.token_urlsafe(24), json.dumps({"agent_id": "main"}).encode()
    h = {**PUB, "x-hq-gw": "TD-A", "x-hq-agent": "main", "x-hq-ts": str(ts), "x-hq-nonce": nonce,
         "x-hq-sig": gw_sign(TDA_SECRET.encode(), "TD-A", "POST", f"{P}/budget/check", ts, nonce, raw, "main"),
         "content-type": "application/json"}
    assert gated.c.post(f"{P}/budget/check", content=raw, headers=h).status_code == 200
    assert (gated.c.post(f"{P}/budget/check", content=raw, headers=h).json()) == DENIED
    # a forged Host claiming the private network through the edge still reaches only HQ and /health
    assert gated.c.get("/internal/v1/basht/sessions", headers={"host": "safwan-api.railway.internal"}).status_code == 404


def test_the_gate_and_the_verifier_share_the_scope_key():
    from app.hq import auth

    assert ingress.AUTHENTICATED_SCOPE_KEY == auth.AUTHENTICATED_SCOPE_KEY
