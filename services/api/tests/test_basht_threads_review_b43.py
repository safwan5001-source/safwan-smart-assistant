"""B4, the API parts of the review of the app step (b43-app): B1 (an explicit `no_send` 404), I5 (a plugin approval's severity and
tool), follow-up (a) the unresolved sends of the account's visible conversations, follow-up (b) writeLinkProfile / threads in the
engine-status view. Every change is additive and flag-gated; each test fails without its change. Real PostgreSQL (PG16 and PG18)."""
from __future__ import annotations

from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app import basht_chat as bc
from app.main import app
from tests.basht_threads_support import ALL_FEATURES, OTHER, K, age_send, call, new_thread, no_answer, send, threads_env  # noqa: F401 - fixture

SEND_RE = r"/threads/(?P<tid>[^/]+)/send"


@pytest.fixture
def client(threads_env):
    return TestClient(app)


@pytest.fixture
def engine(threads_env):
    return threads_env


# ── B1: "no such send" is said explicitly, never confused with a hidden conversation or the flag off ───────────────────────────
def test_status_of_an_id_never_reserved_is_404_no_send(client, engine):
    t = new_thread(client)
    for path in ("/sends/status", "/sends/abandon"):
        r = call(client, path, {"tid": t["tid"], "client_msg_id": K(77)})
        assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found", "reason": "no_send"}, path
    r = call(client, "/sends/resend", {"tid": t["tid"], "client_msg_id": K(77), "message": "x"})
    assert r.json()["detail"] == {"code": "not_found", "reason": "no_send"}
    assert engine.thread_calls() == []


def test_a_send_of_another_conversation_is_no_send_here(client, engine):
    a, b = new_thread(client), new_thread(client)
    assert send(client, a["tid"], K(1)).json()["send"]["state"] == "accepted"
    r = call(client, "/sends/status", {"tid": b["tid"], "client_msg_id": K(1)})
    assert r.json()["detail"] == {"code": "not_found", "reason": "no_send"}


def test_a_hidden_conversation_is_a_bare_404_even_for_a_send_that_exists(client, engine):
    """The review's B1 case: the message WAS sent, then the conversation was deleted (hidden) from another device."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    assert send(client, t["tid"], K(2)).json()["send"]["state"] == "unknown"
    assert call(client, "/patch", {"tid": t["tid"], "hidden": True, "version": t["version"]}).status_code == 200
    r = call(client, "/sends/status", {"tid": t["tid"], "client_msg_id": K(2)})
    assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found"}  # never "no_send": the row exists


def test_another_accounts_conversation_is_a_bare_404(client, engine):
    t = new_thread(client)
    r = call(client, "/sends/status", {"tid": t["tid"], "client_msg_id": K(3)}, OTHER)
    assert r.status_code == 404 and "reason" not in r.json()["detail"]


def test_flag_off_rollback_is_a_bare_404(client, engine, monkeypatch):
    t = new_thread(client)
    monkeypatch.setenv("BASHT_THREADS", "off")
    r = call(client, "/sends/status", {"tid": t["tid"], "client_msg_id": K(4)})
    assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found"}


# ── follow-up (a): the account's unsettled sends, so «غير مؤكدة» bubbles survive a reload ─────────────────────────────────────
def test_pending_lists_unknown_interrupted_and_reserved_of_visible_conversations_only(client, engine, pg_owner):
    a, b, h = new_thread(client), new_thread(client), new_thread(client)
    assert send(client, a["tid"], K(10)).json()["send"]["state"] == "accepted"  # settled-ish: not listed
    assert send(client, b["tid"], K(12)).json()["send"]["state"] == "accepted"
    engine.on("POST", SEND_RE, no_answer)
    assert send(client, a["tid"], K(11)).json()["send"]["state"] == "unknown"
    assert send(client, h["tid"], K(13)).json()["send"]["state"] == "unknown"
    pg_owner.execute("UPDATE basht_sends SET state = 'interrupted' WHERE client_msg_id = %s", (UUID(K(12)),))
    assert call(client, "/patch", {"tid": h["tid"], "hidden": True, "version": h["version"]}).status_code == 200
    before = len(engine.calls)
    r = call(client, "/sends/pending", {})
    assert r.status_code == 200
    got = {(s["client_msg_id"], s["tid"], s["state"]) for s in r.json()["sends"]}
    assert got == {(K(11), a["tid"], "unknown"), (K(12), b["tid"], "interrupted")}
    assert all("message" not in s and "text" not in s for s in r.json()["sends"])  # the API keeps no text
    assert len(engine.calls) == before  # never an engine call


def test_pending_turns_a_stale_reservation_unknown_and_never_shows_another_account(client, engine, pg_owner):
    t = new_thread(client)
    pg_owner.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256) SELECT account_id, %s, id, %s "
                     "FROM basht_threads WHERE id = %s", (UUID(K(20)), b"\x00" * 32, UUID(hex=t["tid"])))
    age_send(pg_owner, K(20), 120)
    assert [(s["client_msg_id"], s["state"]) for s in call(client, "/sends/pending", {}).json()["sends"]] == [(K(20), "unknown")]
    assert call(client, "/sends/pending", {}, OTHER).status_code == 404  # not the approved owner: as every thread route


def test_pending_needs_the_flag_and_an_account(client, engine, monkeypatch):
    assert call(client, "/sends/pending", {}, account=None).json()["detail"] == {"code": "owner_session_required"}
    monkeypatch.setenv("BASHT_THREADS", "off")
    assert call(client, "/sends/pending", {}).status_code == 404


# ── I5: a plugin approval's severity and tool (flag on only) ─────────────────────────────────────────────────────────────────
def _approvals(engine, rows):
    engine.on("GET", r"/approvals", lambda c: (200, {"ok": True, "approvals": rows, "link": {"state": "up"}}))


def test_plugin_severity_and_tool_pass_allow_listed(client, engine):
    base = {"kind": "plugin", "session": "app", "isApp": True, "title": "تشغيل مستأنف بعد إعادة التشغيل", "thread": "legacy"}
    _approvals(engine, [{"id": "plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5f6", **base, "severity": "critical", "toolName": "daftra-mcp__execute_tools"},
                        {"id": "plugin:0000000a-1b2c-4d5e-8f90-a1b2c3d4e5f6", **base, "severity": "catastrophic", "toolName": "rm -rf /"},
                        {"id": "plugin:0000000b-1b2c-4d5e-8f90-a1b2c3d4e5f6", **base, "severity": "warning", "toolName": "x" * 65}])
    call(client, "/list", {})  # the legacy row exists: the approval's thread is the owner's own
    rows = call(client, "/internal/v1/basht/approvals", None, method="GET").json()["approvals"]
    assert rows[0]["severity"] == "critical" and rows[0]["tool_name"] == "daftra-mcp__execute_tools"
    assert "severity" not in rows[1] and "tool_name" not in rows[1]
    assert rows[2]["severity"] == "warning" and "tool_name" not in rows[2]


def test_plugin_detail_passes_capped_and_only_with_the_flag(client, engine, monkeypatch):
    base = {"kind": "plugin", "session": "app", "isApp": True, "title": "t", "thread": "legacy"}
    long = "Allow exec? Shell: [; curl] Preview: exec: " + "x" * 600
    _approvals(engine, [{"id": "plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5f6", **base, "detail": long},
                        {"id": "plugin:0000000a-1b2c-4d5e-8f90-a1b2c3d4e5f6", **base, "detail": 42},
                        {"id": "plugin:0000000b-1b2c-4d5e-8f90-a1b2c3d4e5f6", **base}])
    call(client, "/list", {})
    rows = call(client, "/internal/v1/basht/approvals", None, method="GET").json()["approvals"]
    assert len(rows[0]["detail"]) <= 480 and rows[0]["detail"].startswith("Allow exec? Shell: [; curl] Preview: exec: x")
    assert "detail" not in rows[1] and "detail" not in rows[2]
    monkeypatch.setenv("BASHT_THREADS", "off")
    off = call(client, "/internal/v1/basht/approvals", None, method="GET").json()["approvals"]
    assert all("detail" not in r for r in off)


def test_plugin_fields_are_not_passed_with_the_flag_off(client, engine, monkeypatch):
    _approvals(engine, [{"id": "plugin:5e3c1f0a-1b2c-4d5e-8f90-a1b2c3d4e5f6", "kind": "plugin", "session": "app", "severity": "critical", "toolName": "t"}])
    monkeypatch.setenv("BASHT_THREADS", "off")
    row = call(client, "/internal/v1/basht/approvals", None, account=None, method="GET").json()["approvals"][0]
    assert "severity" not in row and "tool_name" not in row and "thread" not in row


# ── follow-up (b): writeLinkProfile and threads in the engine-status view (flag on only) ─────────────────────────────────────
def _status(engine, **extra):
    engine.on("GET", r"/status", lambda c: (200, {"ok": True, "features": ALL_FEATURES, **extra}))
    bc.reset_limits()
    with bc._lock:  # noqa: SLF001
        bc._status_cache.clear()  # noqa: SLF001


def test_write_link_profile_and_resume_guard_pass_with_the_flag_on(client, engine):
    _status(engine, writeLinkProfile="A", threads={"writeLink": "up", "resumeGuard": {"configured": True}, "definiteRefusals": ["busy"]})
    v = call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()
    assert v["writeLinkProfile"] == "A" and v["threads"] == {"writeLink": "up", "resumeGuard": {"configured": True}}
    _status(engine, writeLinkProfile="Z", threads={"writeLink": "sideways", "resumeGuard": {"configured": "yes"}})
    v = call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()
    assert "writeLinkProfile" not in v and v["threads"] == {}
    _status(engine, threads={"resumeGuard": {"configured": None}})
    assert call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()["threads"] == {"resumeGuard": {"configured": None}}


def test_engine_status_is_unchanged_with_the_flag_off(client, engine, monkeypatch):
    _status(engine, writeLinkProfile="A", threads={"writeLink": "up", "resumeGuard": {"configured": True}})
    monkeypatch.setenv("BASHT_THREADS", "off")
    v = call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()
    assert "writeLinkProfile" not in v and "threads" not in v
