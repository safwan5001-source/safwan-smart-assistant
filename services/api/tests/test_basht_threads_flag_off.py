"""B4: with BASHT_THREADS off (unset, or anything but exactly "on") every existing route behaves exactly as before, and the thread
routes do not exist (401 unsigned like every /internal route, 404 signed) — no database, no engine call. No database needed here."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app.service_auth as sa
from app import basht_chat as bc
from app import basht_threads as bt
from app.main import app
from app.service_auth import MemoryNonceStore
from tests.basht_threads_support import ALL_FEATURES, OWNER, TOKEN, URL, Engine, K, call

THREAD_ROUTES = sorted({r.path.removeprefix("/internal/v1/basht/threads") for r in bt.router.routes})


@pytest.fixture(params=[None, "off", "ON", "1", "true", "on "])
def off(request, monkeypatch):
    for k, v in {"APP_ENV": "test", "SERVICE_AUTH_SECRET": "unit-test-secret-0123456789abcdef-0123456789abcdef", "SERVICE_NONCE_STORE": "memory",
                 "BASHT_CORE_URL": URL, "BASHT_APP_TOKEN": TOKEN, "APP_DATABASE_URL": "postgresql://must-not-be-used@127.0.0.1:1/x"}.items():
        monkeypatch.setenv(k, v)
    if request.param is None:
        monkeypatch.delenv("BASHT_THREADS", raising=False)
    else:
        monkeypatch.setenv("BASHT_THREADS", request.param)
    monkeypatch.setattr(sa, "_memory_store", MemoryNonceStore())
    bc.reset_limits()
    engine = Engine()  # the engine DOES advertise threads: the API must still not use or pass them on
    engine.on("POST", r"/new", lambda c: (200, {"ok": True, "at": 7, "earlier": False}))
    engine.on("GET", r"/approvals", lambda c: (200, {"ok": True, "approvals": [{"id": "approval-0001", "kind": "exec", "session": "app", "thread": "a" * 32}]}))
    engine.on("GET", r"/events\?after=0", lambda c: (200, {"ok": True, "epoch": "abcdef", "latest": 1, "events": [
        {"id": 1, "type": "chat.final", "at": 1, "thread": "a" * 32}]}))
    monkeypatch.setattr(bc, "urlopen", engine)
    return engine


def test_thread_routes_do_not_exist(off):
    client = TestClient(app)
    assert len(THREAD_ROUTES) == 22  # + /sends/pending (review follow-up a), + /read (B6-2)
    for path in THREAD_ROUTES:
        body = {"tid": "legacy", "client_msg_id": K(1), "run_id": K(1), "message": "x", "tids": ["legacy"], "q": "x", "msg": "abcdefgh",
                "ref": "a" * 32, "model": "m", "level": "low", "mode": "on"}
        assert call(client, path, body).status_code == 404 and call(client, path, body).json()["detail"] == {"code": "not_found"}, path
        assert call(client, path, None, account=None).status_code in (401, 404)
        raw = client.post("/internal/v1/basht/threads" + path, json=body)  # unsigned: 401, as every /internal route
        assert raw.status_code == 401
    assert off.calls == []  # not even /status was read


def test_existing_routes_are_unchanged(off):
    client = TestClient(app)
    r = call(client, "/internal/v1/basht/new", {}, account=None)
    assert r.status_code == 200 and r.json() == {"at": 7, "earlier": False}
    assert [c["path"] for c in off.calls] == ["/new"]  # no /status read for the refusal check
    es = call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()
    assert es["features"] == ALL_FEATURES[:9]  # the thread ids are not passed on
    ap = call(client, "/internal/v1/basht/approvals", None, account=None, method="GET").json()
    assert "thread" not in ap["approvals"][0] and "thread_title" not in ap["approvals"][0]
    ev = call(client, "/internal/v1/basht/events", {}, account=None).json()
    assert "thread" not in ev["events"][0]
    assert not any(c["path"].startswith("/threads") for c in off.calls)


def test_flag_on_changes_only_the_documented_surfaces(monkeypatch, off):
    """The same requests with the flag on: /new is refused (use /threads/legacy/reset), the capabilities and `thread` are passed on."""
    monkeypatch.setenv("BASHT_THREADS", "on")
    client = TestClient(app)
    r = call(client, "/internal/v1/basht/new", {}, account=None)
    assert r.status_code == 409 and r.json()["detail"] == {"code": "use_legacy_reset"}
    assert not any(c["path"] == "/new" for c in off.calls)
    assert call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()["features"] == ALL_FEATURES
    ev = call(client, "/internal/v1/basht/events", {}, account=None).json()
    assert ev["events"][0]["thread"] == "unknown"  # review M-8: not provably the caller's own conversation
    ap = call(client, "/internal/v1/basht/approvals", None, account=None, method="GET").json()
    assert ap["approvals"][0]["thread"] == "unknown"  # no account: never a title, never claimed as one of ours
    # an engine WITHOUT threads: /new works as before even with the flag on (never a dead end for the legacy app)
    off.features = ALL_FEATURES[:9]
    bc.reset_limits()
    assert call(client, "/internal/v1/basht/new", {}, account=None).status_code == 200


def test_the_photo_body_ceiling_exists_only_with_the_flag_on(off, monkeypatch):
    """Review M-6: flag off, /threads/send and /threads/sends/resend keep the generic 1 MiB pre-signature ceiling."""
    client = TestClient(app)
    big = b"x" * (2 * 1024 * 1024)
    for path in ("/internal/v1/basht/threads/send", "/internal/v1/basht/threads/sends/resend"):
        assert client.post(path, content=big, headers={"content-type": "application/json"}).status_code == 413
    monkeypatch.setenv("BASHT_THREADS", "on")
    for path in ("/internal/v1/basht/threads/send", "/internal/v1/basht/threads/sends/resend"):
        assert client.post(path, content=big, headers={"content-type": "application/json"}).status_code != 413  # past the ceiling
