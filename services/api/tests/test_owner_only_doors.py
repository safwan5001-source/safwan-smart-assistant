"""B4-sec I-3 (defence in depth): a valid session of an account that is NOT the approved owner opens nothing.

The product cannot make such a session (code login and passkeys both resolve to the owner), so these tests make one directly with the
API's own create_session, as the campaign did. Checked at the API, against real PostgreSQL (runtime role, RLS):
- /internal/v1/auth/session (the BFF door's lookup) answers a non-owner session exactly like an unknown one, and says `owner: true`
  for the owner — with and without migration 0007's basht_is_owner (the rule then comes from auth_ensure_owner, 0005);
- every pre-B4 BASHT route (approvals, decide, approvals history, the legacy chat, media, history, search, voice, model) refuses a
  call that acts for a non-owner account (404, no engine call), and is unchanged for the owner and for a call with no account;
- the decide answer's conversation goes through the same ownership filter as the lists.
"""
from __future__ import annotations

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.auth import owner as ow
from app.auth.sessions import create_session
from app.main import app
from tests.basht_threads_support import OTHER, OWNER, call, new_thread, threads_env  # noqa: F401 - fixture

AID = "2f075550-246c-4742-97d7-5268e18d63d2"
APPROVAL = {"id": AID, "kind": "exec", "summary": "echo MSGTOKAP", "session": "app", "isApp": True, "decisions": ["allow-once", "deny"],
            "createdAt": 1000, "expiresAt": 1800000, "thread": "legacy"}


@pytest.fixture
def client(threads_env):
    return TestClient(app)


@pytest.fixture
def engine(threads_env):
    e = threads_env
    e.on("GET", r"/approvals", lambda c: (200, {"ok": True, "approvals": [APPROVAL], "link": {"state": "up"}}))
    e.on("GET", r"/approvals/history\?limit=\d+", lambda c: (200, {"ok": True, "items": [{**APPROVAL, "status": "resolved", "decision": "deny"}]}))
    e.on("POST", r"/approvals/(?P<id>[^/]+)", lambda c: (200, {"ok": True, "applied": True, "approval": {**APPROVAL, "status": "resolved",
                                                                                                       "decision": c["body"]["decision"]}}))
    e.on("POST", r"/send", lambda c: (200, {"ok": True, "runId": "d65fc949-4113-4cbe-a1a1-29f47545d14c"}))
    e.on("GET", r"/history\?.*", lambda c: (200, {"ok": True, "messages": []}))
    e.on("GET", r"/sessions", lambda c: (200, {"ok": True, "sessions": []}))
    return e


def _session(dsn: str, account) -> str:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET ROLE safwan_app")
        secret, _ = create_session(conn, account, pepper=ow.session_pepper())
    return secret


def _auth(client, route: str, body: dict):
    return call(client, f"/internal/v1/auth/{route}", body, account=None)


@pytest.mark.parametrize("without_0007", [False, True])
def test_the_session_lookup_opens_for_the_approved_owner_only(client, engine, pg_owner, pg_runtime_dsn, without_0007):
    mine, theirs = _session(pg_runtime_dsn, OWNER), _session(pg_runtime_dsn, OTHER)
    if without_0007:  # an environment where 0007 is not applied yet: the same rule through auth_ensure_owner (0005)
        pg_owner.execute("ALTER FUNCTION basht_is_owner(uuid) RENAME TO basht_is_owner_hidden")
    try:
        r = _auth(client, "session", {"session": mine})
        assert r.status_code == 200 and r.json() == {"account_id": str(OWNER), "owner": True}
        for route in ("session", "sessions/list", "passkeys/list", "logout-all"):
            r = _auth(client, route, {"session": theirs})
            assert r.status_code == 400 and r.json()["detail"] == {"code": "unauthorized"}, route
        assert pg_owner.execute("SELECT count(*) FROM accounts").fetchone()[0] == 2  # nothing was created by the fallback
        # the owner disabled: the next account is the owner from then on (the same rule as auth_ensure_owner) — and the old one is not
        pg_owner.execute("UPDATE accounts SET disabled_at = now() WHERE id = %s", (OWNER,))
        assert _auth(client, "session", {"session": theirs}).json()["account_id"] == str(OTHER)
        assert _auth(client, "session", {"session": mine}).status_code == 400
    finally:
        if without_0007:
            pg_owner.execute("ALTER FUNCTION basht_is_owner_hidden(uuid) RENAME TO basht_is_owner")
    # logging out a device stays possible for any session (it only ends that session)
    assert _auth(client, "logout", {"session": theirs}).json() == {"ok": True}


LEGACY_ROUTES = [
    ("GET", "/internal/v1/basht/approvals", None),
    ("POST", "/internal/v1/basht/approvals/history", {"limit": 5}),
    ("POST", "/internal/v1/basht/approvals/decide", {"id": AID, "decision": "allow-once"}),
    ("POST", "/internal/v1/basht/send", {"message": "مرحبا"}),
    ("POST", "/internal/v1/basht/history", {"key": "agent:main:app:owner", "limit": 20}),
    ("GET", "/internal/v1/basht/sessions", None),
    ("GET", "/internal/v1/basht/runs/d65fc949-4113-4cbe-a1a1-29f47545d14c", None),
    ("POST", "/internal/v1/basht/runs/d65fc949-4113-4cbe-a1a1-29f47545d14c/stop", {}),
    ("GET", "/internal/v1/basht/models", None),
    ("GET", "/internal/v1/basht/model", None),
    ("POST", "/internal/v1/basht/model", {"model": "default"}),
    ("POST", "/internal/v1/basht/thinking", {"level": "low"}),
    ("POST", "/internal/v1/basht/fast", {"mode": "on"}),
    ("POST", "/internal/v1/basht/send-media", {"message": "x", "images": [{"mime": "image/png", "data": "iVBORw0KGgo="}]}),
    ("POST", "/internal/v1/basht/media", {"key": "agent:main:app:owner", "msg": "abcdef", "ref": "0" * 32}),
    ("POST", "/internal/v1/basht/new", {}),
    ("POST", "/internal/v1/basht/search", {"q": "MSGTOK"}),
    ("POST", "/internal/v1/basht/speak", {"text": "مرحبا"}),
    ("GET", "/internal/v1/basht/voice-status", None),
    ("GET", "/internal/v1/basht/engine-status", None),
    ("POST", "/internal/v1/basht/events", {"after": 0}),
]


@pytest.mark.parametrize("method,path,body", LEGACY_ROUTES, ids=[p.rsplit("/basht/", 1)[1] for _, p, _ in LEGACY_ROUTES])
def test_pre_b4_routes_refuse_a_call_for_a_non_owner_account(client, engine, method, path, body):
    before = len(engine.calls)
    r = call(client, path, body, account=OTHER, method=method)
    assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found"}, (path, r.status_code, r.text[:200])
    assert len(engine.calls) == before, path  # refused before the engine is asked anything


def test_the_owner_and_calls_without_an_account_are_unchanged(client, engine):
    for account in (OWNER, None):
        r = call(client, "/internal/v1/basht/approvals", None, account=account, method="GET")
        assert r.status_code == 200 and r.json()["approvals"][0]["summary"] == "echo MSGTOKAP", account
        r = call(client, "/internal/v1/basht/approvals/decide", {"id": AID, "decision": "deny"}, account=account)
        assert r.status_code == 200 and r.json()["applied"] is True, account
        assert call(client, "/internal/v1/basht/send", {"message": "مرحبا"}, account=account).json()["run_id"]
        assert call(client, "/internal/v1/basht/history", {"key": "agent:main:app:owner"}, account=account).status_code == 200


def test_a_disabled_owner_is_refused_and_the_answer_is_cached_briefly_only(client, engine, pg_owner, monkeypatch):
    assert call(client, "/internal/v1/basht/approvals", None, account=OWNER, method="GET").status_code == 200
    pg_owner.execute("UPDATE accounts SET disabled_at = now() WHERE id = %s", (OWNER,))
    assert call(client, "/internal/v1/basht/approvals", None, account=OWNER, method="GET").status_code == 200  # within the 5 s
    monkeypatch.setattr(ow, "OWNER_CACHE_S", 0.0)
    ow.reset_limits()
    assert call(client, "/internal/v1/basht/approvals", None, account=OWNER, method="GET").status_code == 404
    # an account that is not in the database at all
    assert call(client, "/internal/v1/basht/approvals", None, account=OTHER, method="GET").status_code == 200  # OTHER is the owner now


def test_the_decide_answer_s_conversation_goes_through_the_ownership_filter(client, engine, pg_owner):
    mine = new_thread(client, title="خاصتي")
    hidden = new_thread(client)
    call(client, "/patch", {"tid": hidden["tid"], "hidden": True, "version": hidden["version"]})
    for thread, want, title in ((mine["tid"], mine["tid"], "خاصتي"), (hidden["tid"], "unknown", None), ("f" * 32, "unknown", None)):
        engine.on("POST", r"/approvals/(?P<id>[^/]+)", lambda c, th=thread: (200, {"ok": True, "applied": True, "approval": {**APPROVAL, "thread": th,
                                                                                                                     "status": "resolved", "decision": "deny"}}))
        a = call(client, "/internal/v1/basht/approvals/decide", {"id": AID, "decision": "deny"}).json()["approval"]
        assert a["thread"] == want and a.get("thread_title") == title, thread


def test_an_unknown_account_never_makes_the_fallback_create_an_owner(client, engine, pg_owner):
    """Without 0007 the rule comes from auth_ensure_owner(), which creates the owner account when there is NONE: a signed call for an
    account that does not exist must never reach it (it would plant an owner)."""
    pg_owner.execute("TRUNCATE accounts CASCADE")
    pg_owner.execute("ALTER FUNCTION basht_is_owner(uuid) RENAME TO basht_is_owner_hidden")
    try:
        assert call(client, "/internal/v1/basht/approvals", None, account=OWNER, method="GET").status_code == 404
    finally:
        pg_owner.execute("ALTER FUNCTION basht_is_owner_hidden(uuid) RENAME TO basht_is_owner")
    assert pg_owner.execute("SELECT count(*) FROM accounts").fetchone()[0] == 0


def test_the_owner_answer_is_kept_5_seconds_by_the_clock_and_a_refusal_is_never_kept(client, engine, pg_owner, monkeypatch):
    """B4-sec m-5 (mutants M17, M18): the positive answer expires by time.monotonic, without any reset; a refusal is asked again."""
    clock = [1000.0]
    monkeypatch.setattr(ow.time, "monotonic", lambda: clock[0])
    ow.reset_limits()
    assert call(client, "/internal/v1/basht/approvals", None, account=OWNER, method="GET").status_code == 200
    pg_owner.execute("UPDATE accounts SET disabled_at = now() WHERE id = %s", (OWNER,))
    clock[0] += 4.9
    assert call(client, "/internal/v1/basht/approvals", None, account=OWNER, method="GET").status_code == 200  # still within 5 s
    clock[0] += 0.2
    assert call(client, "/internal/v1/basht/approvals", None, account=OWNER, method="GET").status_code == 404  # expired: asked again
    # OTHER was refused while OWNER was the owner; once OWNER is disabled it is the owner at once (a refusal is never cached)
    pg_owner.execute("UPDATE accounts SET disabled_at = NULL WHERE id = %s", (OWNER,))
    assert call(client, "/internal/v1/basht/approvals", None, account=OTHER, method="GET").status_code == 404
    assert call(client, "/internal/v1/basht/approvals", None, account=OTHER, method="GET").status_code == 404  # a refusal opens nothing later
    pg_owner.execute("UPDATE accounts SET disabled_at = now() WHERE id = %s", (OWNER,))
    assert call(client, "/internal/v1/basht/approvals", None, account=OTHER, method="GET").status_code == 200


CONTROL_ROUTES = [("GET", "/internal/v1/basht/automations", None), ("GET", "/internal/v1/basht/automations/job-1/runs", None),
                  ("POST", "/internal/v1/basht/automations/job-1/run", {}), ("POST", "/internal/v1/basht/automations/job-1/enabled", {"enabled": True}),
                  ("GET", "/internal/v1/basht/usage", None), ("GET", "/internal/v1/basht/memory/status", None),
                  ("POST", "/internal/v1/basht/memory/search", {"q": "x"}), ("POST", "/internal/v1/basht/memory/item", {"id": "x"}),
                  ("POST", "/internal/v1/basht/memory/file", {"path": "MEMORY.md"}), ("GET", "/internal/v1/basht/capabilities", None),
                  ("POST", "/internal/v1/browser/tasks", {"url": "https://example.com"}), ("GET", "/internal/v1/browser/tasks/t1", None),
                  ("POST", "/internal/v1/browser/tasks/t1/cancel", {}), ("GET", "/internal/v1/browser/tasks/t1/screenshot", None),
                  ("POST", "/internal/v1/browser/tasks/t1/actions", {"kind": "click"}), ("POST", "/internal/v1/browser/tasks/t1/actions/1/approve", {}),
                  ("POST", "/internal/v1/browser/tasks/t1/actions/1/reject", {}), ("POST", "/internal/v1/browser/tasks/t1/finish", {})]


@pytest.mark.parametrize("method,path,body", CONTROL_ROUTES, ids=[p.split("/v1/", 1)[1] for _, p, _ in CONTROL_ROUTES])
def test_m1_control_and_browser_routes_refuse_a_non_owner_account(client, engine, method, path, body):
    """B4-sec m-1: BASHT's scheduled tasks, usage, memory, capabilities and the browser tasks: the same owner-only rule."""
    from app.audit import audit_log
    before = len(engine.calls)
    audit_log.clear()
    r = call(client, path, body, account=OTHER, method=method)
    assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found"}, (path, r.status_code, r.text[:200])
    assert len(engine.calls) == before
    # refused by the owner rule itself (a browser task id that does not exist would also be a 404: the audit tells them apart)
    assert [e["event"] for e in audit_log.recent(5)] == ["auth.owner_only"], audit_log.recent(5)
