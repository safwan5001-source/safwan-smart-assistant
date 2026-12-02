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
    for off in ("", "0", "off", "false"):
        monkeypatch.setenv(ingress.FLAG, off)
        assert ingress.mode() is None
    monkeypatch.setenv(ingress.FLAG, "HQ-Only")
    assert ingress.mode() == "hq-only"
    monkeypatch.setenv(ingress.FLAG, "all")
    with pytest.raises(RuntimeError):                     # a typo fails the start, never silently opens or closes routes
        ingress.mode()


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
    assert r.status_code == 404 and r.json() == {"detail": {"code": "not_found"}}
    assert c.post("/internal/v1/hq/agents", headers=headers).status_code == 200
    assert c.get("/health", headers=headers).status_code == 200
    assert c.post("/health", headers=headers).status_code == 404
    assert c.get("/internal/v1/hq", headers=headers).status_code == 404          # the prefix itself is not a route
    assert c.post("/internal/v1/hq/../basht/chat", headers=headers).status_code == 404
    assert c.post("/internal/v1/hq/%2e%2e/basht/chat", headers=headers).status_code == 404


_MAIN_PROBE = """
import json
from fastapi.testclient import TestClient
from app.hq.ingress import HQPublicIngressMiddleware
from app.main import app
c = TestClient(app)
print(json.dumps({"installed": [m.cls is HQPublicIngressMiddleware for m in app.user_middleware],
                  "health": c.get("/health").status_code, "openapi": c.get("/openapi.json").status_code,
                  "docs": c.get("/docs").status_code,
                  "openapi_private": c.get("/openapi.json", headers={"host": "safwan-api.railway.internal:8000"}).status_code}))
"""


@pytest.mark.parametrize("flag", [None, "hq-only"])
def test_main_installs_the_guard_only_when_asked(flag):
    """app.main builds a process-wide registry, so each variant is imported in its own interpreter."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {k: v for k, v in os.environ.items() if k not in (ingress.FLAG, "HQ_CONTROL_PLANE_ENABLED")}
    if flag:
        env[ingress.FLAG] = flag
    out = subprocess.run([sys.executable, "-c", _MAIN_PROBE], capture_output=True, text=True, env=env, timeout=60,
                         cwd=Path(__file__).resolve().parents[1], check=True).stdout
    r = json.loads(out.strip().splitlines()[-1])
    assert r["health"] == 200 and r["openapi_private"] == 200
    if flag:
        assert r["installed"][0] is True and r["installed"].count(True) == 1          # outermost, once
        assert (r["openapi"], r["docs"]) == (404, 404)
    else:
        assert True not in r["installed"]
        assert (r["openapi"], r["docs"]) == (200, 200)                               # unchanged without the flag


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
