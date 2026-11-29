"""B4 (P2-B4-2): the API's thread routes end to end: signed call with an account -> FastAPI -> real PostgreSQL (runtime role, RLS)
-> a FAKE engine bridge that records every call. Each guarantee has a test that fails without it."""
from __future__ import annotations

import json
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app import basht_threads as bt
from app.audit import audit_log
from app.main import app
from tests.basht_threads_support import (BOOT, BOOT2, OLD_FEATURES, OTHER, OWNER, K, age_send, call, new_thread, no_answer, row,
                                         send, threads_env)  # noqa: F401 - fixture

LEGACY_ID = UUID("6c656761-6379-4000-8000-000000000000")
SEND_RE = r"/threads/(?P<tid>[^/]+)/send"


@pytest.fixture
def client(threads_env):
    return TestClient(app)


@pytest.fixture
def engine(threads_env):
    return threads_env


# ── the account, the owner binding ───────────────────────────────────────────────────────────────────────────────────────────
def test_every_route_needs_an_acting_account(client, engine):
    for path, body in (("/list", {}), ("/create", {}), ("/send", {"tid": "legacy", "client_msg_id": K(1), "message": "x"}),
                       ("/history", {"tid": "legacy"}), ("/run", {"tid": "legacy", "run_id": K(1)}), ("/legacy/reset", {})):
        r = call(client, path, body, account=None)
        assert r.status_code == 403 and r.json()["detail"] == {"code": "owner_session_required"}, path
    assert engine.thread_calls() == []


def test_the_legacy_conversation_is_bound_to_the_approved_owner_only(client, engine, pg_owner):
    r = call(client, "/list", {}, OTHER)  # the other account asks FIRST: refused (not the owner: review M-8), nothing is claimed
    assert r.status_code == 404
    assert pg_owner.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 0
    lst = call(client, "/list", {}).json()["threads"]
    assert [(t["tid"], t["legacy"], t["title"]) for t in lst] == [("legacy", True, "المحادثة الأساسية")]
    assert pg_owner.execute("SELECT account_id FROM basht_threads WHERE legacy").fetchall() == [(OWNER,)]
    # the other account can neither read, write, send to nor reset it, and learns nothing (404, like a thread that does not exist)
    for path, body in (("/get", {"tid": "legacy"}), ("/history", {"tid": "legacy"}), ("/patch", {"tid": "legacy", "pinned": True}),
                       ("/send", {"tid": "legacy", "client_msg_id": K(9), "message": "x"}), ("/model/get", {"tid": "legacy"}),
                       ("/legacy/reset", {}), ("/sends/status", {"tid": "legacy", "client_msg_id": K(9)})):
        r = call(client, path, body, OTHER)
        assert r.status_code == 404, (path, r.text)
    assert engine.thread_calls() == []
    assert call(client, "/get", {"tid": "legacy"}).status_code == 200


def test_without_owner_login_every_thread_route_fails_closed(client, engine, monkeypatch, pg_owner):
    monkeypatch.delenv("OWNER_ACCESS_CODE")
    for path, body in (("/list", {}), ("/create", {}), ("/send", {"tid": "legacy", "client_msg_id": K(1), "message": "x"})):
        assert call(client, path, body).status_code == 404, path
    assert pg_owner.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 0
    assert engine.thread_calls() == []


def test_a_second_account_cannot_use_any_thread_route(client, engine, pg_owner):
    """Review M-8: the conversations live in the OWNER's engine agent; another account with a session is refused everywhere."""
    for path, body in (("/list", {}), ("/create", {}), ("/send", {"tid": "c" * 32, "client_msg_id": K(1), "message": "x"}),
                       ("/search", {"q": "x"}), ("/state", {"tids": ["legacy"]}), ("/legacy/reset", {})):
        assert call(client, path, body, OTHER).status_code == 404, path
    assert pg_owner.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 0 and engine.thread_calls() == []


def test_an_owner_login_session_account_is_the_one_bound(client, engine, pg_owner):
    """End to end with the real owner login: the account the owner code yields is the account the legacy row binds to."""
    pg_owner.execute("TRUNCATE accounts CASCADE")
    r = call(client, "/internal/v1/auth/login/code", {"code": "owner-code-0123456789-ABCDEFGHIJKLmnop"}, account=None)
    owner = UUID(r.json()["account_id"])
    pg_owner.execute("INSERT INTO accounts (id, display_name) VALUES (%s, 'later')", (OTHER,))
    assert call(client, "/list", {}, OTHER).status_code == 404
    assert [t["tid"] for t in call(client, "/list", {}, owner).json()["threads"]] == ["legacy"]
    assert pg_owner.execute("SELECT account_id FROM basht_threads WHERE legacy").fetchall() == [(owner,)]


def test_a_disabled_account_is_refused(client, engine, pg_owner):
    pg_owner.execute("UPDATE accounts SET disabled_at = now() WHERE id = %s", (OTHER,))
    assert call(client, "/list", {}, OTHER).status_code == 403


def test_another_accounts_thread_is_404_everywhere(client, engine):
    t = new_thread(client)
    for path, body in (("/get", {"tid": t["tid"]}), ("/history", {"tid": t["tid"]}), ("/patch", {"tid": t["tid"], "pinned": True}),
                       ("/send", {"tid": t["tid"], "client_msg_id": K(1), "message": "x"}), ("/state", {"tids": [t["tid"]]}),
                       ("/model/get", {"tid": t["tid"]}), ("/restore", {"tid": t["tid"]})):
        r = call(client, path, body, OTHER)
        assert (r.status_code, r.json().get("threads")) in ((404, None), (200, {})), (path, r.text)
    assert engine.thread_calls() == []


@pytest.mark.parametrize("tid", ["AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "{" + "a" * 32 + "}", "urn:uuid:" + "a" * 32, "a" * 31, "Legacy",
                                 "legacy ", "../" + "a" * 29, "a" * 32 + "\n", "6c656761-6379-4000-8000-000000000000"])
def test_a_bad_tid_is_refused_never_repaired(client, engine, tid):
    r = call(client, "/send", {"tid": tid, "client_msg_id": K(1), "message": "x"})
    assert r.status_code in (400, 422) and engine.thread_calls() == []


# ── list, create, patch ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_create_uses_the_date_title_and_is_idempotent_with_a_tid(client, engine, pg_owner):
    t = new_thread(client)
    assert t["title"].startswith("محادثة · ") and t["title_source"] == "default" and not t["legacy"]
    tid = "c" * 32
    a = call(client, "/create", {"tid": tid, "title": "  فواتير   نوفمبر "}).json()
    b = call(client, "/create", {"tid": tid}).json()
    assert a["created"] is True and b["created"] is False and a["thread"]["title"] == "فواتير نوفمبر" == b["thread"]["title"]
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 'x')", (OTHER, UUID(hex="e" * 32)))
    assert call(client, "/create", {"tid": "e" * 32}).json()["detail"] == {"code": "tid_taken"}  # another account's id
    assert call(client, "/create", {"tid": LEGACY_ID.hex}).json()["detail"] == {"code": "tid_taken"}
    assert engine.thread_calls() == []  # a new conversation touches nothing in the engine: it starts on the default model


def test_create_limits(client, engine, pg_owner):
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title, created_at) SELECT %s, gen_random_uuid(), 't', now() - interval '2 hours' "
                     "FROM generate_series(1, 499)", (OWNER,))
    new_thread(client)
    assert call(client, "/create", {}).json()["detail"] == {"code": "thread_limit"}
    pg_owner.execute("UPDATE basht_threads SET hidden_at = now() WHERE account_id = %s", (OWNER,))
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title) SELECT %s, gen_random_uuid(), 't' FROM generate_series(1, 29)", (OWNER,))
    r = call(client, "/create", {})
    assert r.status_code == 429 and r.json()["detail"] == {"code": "rate_limited"}


def test_patch_rules_version_pins_archive_hide_restore(client, engine, pg_owner):
    call(client, "/list", {})
    a, b = new_thread(client), new_thread(client)
    # title / archive / hide need the version; a stale one is 409 with the current version
    assert call(client, "/patch", {"tid": a["tid"], "title": "x"}).json()["detail"]["reason"] == "version_required"
    r = call(client, "/patch", {"tid": a["tid"], "title": "اسم", "version": a["version"]})
    assert r.json()["thread"]["title_source"] == "owner" and r.json()["thread"]["version"] == a["version"] + 1
    assert call(client, "/patch", {"tid": a["tid"], "title": "y", "version": a["version"]}).json()["detail"] == {"code": "version_conflict", "version": 2}
    # pin / unpin: no version, idempotent
    p1 = call(client, "/patch", {"tid": a["tid"], "pinned": True}).json()["thread"]
    p2 = call(client, "/patch", {"tid": a["tid"], "pinned": True}).json()["thread"]
    assert p1["pinned"] and p2["pinned_at"] == p1["pinned_at"]
    assert not call(client, "/patch", {"tid": b["tid"], "pinned": False}).json()["thread"]["pinned"]
    # archive clears the pin; restore does not re-pin; a read moves no version
    v = call(client, "/get", {"tid": a["tid"]}).json()["thread"]["version"]
    arch = call(client, "/patch", {"tid": a["tid"], "archived": True, "version": v}).json()["thread"]
    assert arch["archived"] and not arch["pinned"]
    rest = call(client, "/patch", {"tid": a["tid"], "archived": False, "version": arch["version"]}).json()["thread"]
    assert not rest["archived"] and not rest["pinned"]
    assert call(client, "/patch", {"tid": a["tid"], "read": True}).json()["thread"]["version"] == rest["version"]
    assert call(client, "/patch", {"tid": a["tid"], "pinned": True, "archived": True, "version": rest["version"]}).json()["thread"]["pinned"] is False
    # hide = "delete" with restore: 404 for reads and sends, listed under "hidden", restorable; the legacy one is never hidden
    h = call(client, "/get", {"tid": b["tid"]}).json()["thread"]
    call(client, "/patch", {"tid": b["tid"], "hidden": True, "version": h["version"]})
    assert call(client, "/get", {"tid": b["tid"]}).json()["detail"] == {"code": "not_found", "hidden": True}
    assert call(client, "/history", {"tid": b["tid"]}).status_code == 404
    assert send(client, b["tid"], K(1)).status_code == 404
    assert [t["tid"] for t in call(client, "/list", {"tab": "hidden"}).json()["threads"]] == [b["tid"]]
    h = pg_owner.execute("SELECT version FROM basht_threads WHERE id = %s", (UUID(hex=b["tid"]),)).fetchone()[0]
    assert call(client, "/patch", {"tid": b["tid"], "hidden": False, "version": h}).json()["thread"]["hidden"] is False
    lg = call(client, "/get", {"tid": "legacy"}).json()["thread"]
    assert call(client, "/patch", {"tid": "legacy", "hidden": True, "version": lg["version"]}).json()["detail"] == {"code": "legacy_not_hideable"}
    assert engine.thread_calls() == []
    assert pg_owner.execute("SELECT count(*) FROM basht_threads WHERE account_id = %s", (OWNER,)).fetchone()[0] == 3  # nothing deleted


def test_pin_limit_counts_the_legacy_conversation_and_answers_in_arabic(client, engine):
    call(client, "/list", {})
    assert call(client, "/patch", {"tid": "legacy", "pinned": True}).json()["thread"]["pinned"]
    ts = [new_thread(client) for _ in range(5)]
    for t in ts[:4]:
        assert call(client, "/patch", {"tid": t["tid"], "pinned": True}).status_code == 200
    r = call(client, "/patch", {"tid": ts[4]["tid"], "pinned": True})
    assert r.status_code == 409 and r.json()["detail"] == {"code": "pin_limit", "message": "يمكن تثبيت 5 محادثات كحد أقصى. ألغِ تثبيت إحداها أولًا"}
    # pinned first in a STABLE order: oldest pin on top
    tids = [t["tid"] for t in call(client, "/list", {}).json()["threads"]]
    assert tids[:5] == ["legacy", *[t["tid"] for t in ts[:4]]] and tids[5] == ts[4]["tid"]


def test_list_keyset_pages_by_last_activity_and_tabs(client, engine, pg_owner):
    for i in range(7):
        pg_owner.execute("INSERT INTO basht_threads (account_id, id, title, last_activity_at) VALUES (%s, %s, %s, now() - make_interval(mins => %s))",
                         (OWNER, UUID(int=i + 1), f"t{i}", i))
    pg_owner.execute("UPDATE basht_threads SET archived_at = now() WHERE id = %s", (UUID(int=7),))
    seen, cur = [], None
    while True:
        r = call(client, "/list", {"limit": 2, **({"cursor": cur} if cur else {})}).json()
        seen += [t["title"] for t in r["threads"] if not t["legacy"]]
        cur = r["next_cursor"]
        if not cur:
            break
    assert seen == ["t0", "t1", "t2", "t3", "t4", "t5"]
    assert [t["title"] for t in call(client, "/list", {"tab": "archived"}).json()["threads"]] == ["t6"]
    assert call(client, "/list", {"tab": "archived", "cursor": cur or "eyJiIjoiYWN0aXZlIn0"}).status_code == 400


# ── send: the reservation, the closed list, unknown ────────────────────────────────────────────────────────────────────────────
def test_the_reservation_is_committed_before_the_engine_is_called(client, engine, pg_owner):
    t = new_thread(client)
    seen = {}

    def engine_send(c):
        seen["row"] = row(pg_owner, c["body"]["clientMsgId"])  # ANOTHER connection: only committed data is visible
        return engine.accept(c)
    engine.on("POST", SEND_RE, engine_send)
    r = send(client, t["tid"], K(1)).json()["send"]
    assert seen["row"] is not None and seen["row"]["state"] == "reserved"
    assert r["state"] == "accepted" and r["run_id"] == K(1)
    stored = row(pg_owner, K(1))
    assert (stored["state"], stored["run_id"], stored["engine_boot"], bytes(stored["engine_session_sha256"]).hex()) == ("accepted", K(1), BOOT, "ab" * 32)
    body = next(c for c in engine.calls if c["path"].endswith("/send"))["body"]
    assert body == {"message": "مرحبا", "clientMsgId": K(1)} and next(c for c in engine.calls if c["path"].endswith("/send"))["path"] == f"/threads/{t['tid']}/send"


def test_a_repeated_post_never_calls_the_engine_again(client, engine, pg_owner):
    t = new_thread(client)
    first = send(client, t["tid"], K(1)).json()["send"]
    for _ in range(3):
        again = send(client, t["tid"], K(1)).json()
        assert again["existing"] is True and again["send"]["state"] == first["state"] == "accepted"
    assert engine.count("POST", SEND_RE) == 1
    # the same id with another body, or another thread: conflict, never a second call
    assert send(client, t["tid"], K(1), "نص آخر").json()["detail"] == {"code": "conflict"}
    u = new_thread(client)
    assert send(client, u["tid"], K(1)).json()["detail"] == {"code": "conflict"}
    assert engine.count("POST", SEND_RE) == 1


FIXTURE = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures" / "basht-threads-contract.json").read_text())
SEND_CASES = {k: v for k, v in FIXTURE["cases"].items() if k.startswith("send.") and not k.startswith("send.bad_request_tid")}


@pytest.mark.parametrize("name", sorted(SEND_CASES))
def test_every_recorded_engine_send_answer_lands_in_the_right_state(client, engine, pg_owner, name):
    """The engine's own recorded answers (fixture, engine 7fc95c5) through the real route: 202 -> accepted, the closed list ->
    rejected(code), EVERYTHING else (outcome_unknown, already_sent) -> unknown. Never a second call."""
    case = SEND_CASES[name]
    t = new_thread(client)
    k = K(77)

    def answer(c):
        body = dict(case["body"])
        if case["status"] == 202:
            body.update(runId=c["body"]["clientMsgId"], thread=c["m"]["tid"])
        return case["status"], body
    engine.on("POST", SEND_RE, answer)
    s = send(client, t["tid"], k).json()["send"]
    err = case["body"].get("error")
    want = "accepted" if case["status"] == 202 else "rejected" if err in bt.DEFINITE_REFUSALS else "unknown"
    assert s["state"] == want == row(pg_owner, k)["state"], name
    if want == "rejected":
        assert s["refusal"] == err == row(pg_owner, k)["refusal"]
    assert send(client, t["tid"], k).json()["send"]["state"] == want
    assert engine.count("POST", SEND_RE) == 1


@pytest.mark.parametrize("status,body", [
    (502, {"ok": False, "error": "outcome_unknown", "reason": "ack_lost"}), (502, {"ok": False, "error": "engine_unavailable"}),
    (500, {"ok": False, "error": "busy"}), (503, {"ok": False, "error": "busy"}), (409, {"ok": False, "error": "already_sent"}),
    (404, {"ok": False, "error": "not_found"}), (200, {"ok": True}), (202, {"ok": True, "runId": "x", "ack": "started", "boot": BOOT}),
    (202, {"ok": True, "runId": None, "ack": "weird"}), (409, {"ok": False, "error": "resend_not_allowed"}), (413, b"<html>"),
    (400, {"ok": False, "error": "BUSY"}), (504, b""),
])
def test_anything_outside_the_closed_list_is_unknown(client, engine, pg_owner, status, body):
    t = new_thread(client)
    engine.on("POST", SEND_RE, lambda c: (status, body))
    s = send(client, t["tid"], K(5)).json()["send"]
    assert s["state"] == "unknown" and row(pg_owner, K(5))["state"] == "unknown" and "refusal" not in s


def test_no_http_answer_is_unknown_and_never_resent(client, engine, pg_owner):
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "unknown"
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "unknown"
    assert engine.count("POST", SEND_RE) == 1


def test_a_crash_after_the_reservation_leaves_it_reserved_then_unknown_never_resent(engine, pg_owner):
    client = TestClient(app, raise_server_exceptions=False)
    t = new_thread(client)
    bt._hooks["after_reserve"] = lambda: (_ for _ in ()).throw(RuntimeError("worker killed"))
    assert send(client, t["tid"], K(1)).status_code == 500
    bt._hooks.clear()
    assert engine.count("POST", SEND_RE) == 0 and row(pg_owner, K(1))["state"] == "reserved"
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "reserved"  # still in flight as far as anyone can tell
    age_send(pg_owner, K(1))
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "unknown"  # stale: unknown, never "not sent"
    assert engine.count("POST", SEND_RE) == 0
    # read-only reconciliation finds "<K>:user": accepted, with the engine's CURRENT boot
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/?]+)\?since=\d+",
              lambda c: (200, {"ok": True, "found": True, "complete": True, "wait": "ok", "boot": BOOT2}))
    r = call(client, "/sends/status", {"tid": t["tid"], "client_msg_id": K(1)}).json()
    assert r["send"]["state"] == "accepted" and r["reconcile"] == {"found": True, "complete": True}
    assert row(pg_owner, K(1))["engine_boot"] == BOOT2 and engine.count("POST", SEND_RE) == 0


def test_reconciliation_that_finds_nothing_never_marks_unsent(client, engine, pg_owner):
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(1))
    for found in ({"found": False, "complete": True}, {"found": False, "complete": False}):
        engine.on("GET", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/?]+)\?since=\d+", lambda c, f=found: (200, {"ok": True, **f, "wait": None, "boot": BOOT}))
        assert call(client, "/sends/status", {"tid": t["tid"], "client_msg_id": K(1)}).json()["send"]["state"] == "unknown"
    since = int(next(c for c in engine.calls if "/sends/" in c["path"])["path"].rsplit("=", 1)[1])
    assert abs(since - int(row(pg_owner, K(1))["created_at"].timestamp() * 1000)) <= 1  # reads back from the original send
    assert engine.count("POST", SEND_RE) == 1


def test_one_dispatch_in_flight_per_account(client, engine, pg_owner):
    t, u = new_thread(client), new_thread(client)
    pg_owner.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256) VALUES (%s, %s, %s, %s)",
                     (OWNER, UUID(K(9)), UUID(hex=t["tid"]), b"\x01" * 32))  # a fresh reservation: another worker is mid-call
    r = send(client, u["tid"], K(1))
    assert r.status_code == 409 and r.json()["detail"] == {"code": "busy", "busy_thread": t["tid"]}
    assert row(pg_owner, K(1)) is None and engine.count("POST", SEND_RE) == 0  # no row: the same id may simply be sent later
    age_send(pg_owner, K(9))  # that worker died: its reservation no longer holds the slot
    assert send(client, u["tid"], K(1)).json()["send"]["state"] == "accepted"


def test_checks_before_the_reservation_leave_no_row(client, engine, pg_owner, monkeypatch):
    t = new_thread(client)
    big = "A" * 8_800_000  # 6.6 MB decoded: above the write link's 6 MiB per image
    for k, kw, code in ((K(1), {"message": "/status"}, "command_not_allowed"), (K(2), {"message": "‏!مهم"}, "command_not_allowed"),
                        (K(3), {"message": "   "}, "bad_request"), (K(4), {"message": "x", "images": [{"mime": "image/png", "data": big}]}, "too_large"),
                        (K(5), {"message": "x", "images": [{"mime": "image/bmp", "data": "AAAA"}]}, "bad_request")):
        r = call(client, "/send", {"tid": t["tid"], "client_msg_id": k, **kw})
        assert r.json().get("detail", {}).get("code") == code, (str(kw)[:80], r.status_code, r.text[:300])
        assert row(pg_owner, k) is None
    assert call(client, "/send", {"tid": t["tid"], "client_msg_id": K(0xABCDEF).upper(), "message": "x"}).json()["detail"]["reason"] == "bad_client_msg_id"
    pg_owner.execute("UPDATE basht_threads SET archived_at = now() WHERE id = %s", (UUID(hex=t["tid"]),))
    assert send(client, t["tid"], K(7)).json()["detail"] == {"code": "thread_archived"}
    assert engine.count("POST", SEND_RE) == 0


def test_images_ride_on_the_send_and_change_the_body_hash(client, engine, pg_owner):
    t = new_thread(client)
    img = {"mime": "image/png", "data": "iVBORw0KGgo="}
    assert send(client, t["tid"], K(1), "صورة", images=[img]).json()["send"]["state"] == "accepted"
    assert next(c for c in engine.calls if c["path"].endswith("/send"))["body"]["images"] == [img]
    assert send(client, t["tid"], K(1), "صورة", images=[{**img, "data": "iVBORw0KGgq="}]).json()["detail"] == {"code": "conflict"}


# ── resend: the owner's button, its own route and rules ───────────────────────────────────────────────────────────────────────
def resend(client, tid, k, message="مرحبا", account=OWNER):
    return call(client, "/sends/resend", {"tid": tid, "client_msg_id": k, "message": message}, account)


def test_resend_of_a_definite_refusal_is_a_new_send_that_supersedes_it(client, engine, pg_owner):
    """Review I-1: after a definite refusal nothing reached the gateway, so the owner's resend is a NEW send (a new id derived from
    the refused one, through the ordinary send route); the refused row is superseded. A repeated click never dispatches twice."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy", "busyThread": "legacy"}))
    s = send(client, t["tid"], K(1)).json()["send"]
    assert s["state"] == "rejected" and s["refusal"] == "busy" and s["busy_thread"] == "legacy" and "resend_until" in s
    engine.on("POST", SEND_RE, engine.accept)
    r = resend(client, t["tid"], K(1)).json()
    k2 = str(bt.successor(UUID(K(1))))
    assert r["resent"] is True and r["send"] == {**r["send"], "client_msg_id": k2, "state": "accepted", "supersedes": K(1), "run_id": k2}
    sends = [c for c in engine.calls if c["path"].endswith("/send")]
    assert [c["body"]["clientMsgId"] for c in sends] == [K(1), k2]  # the ordinary send route, never /resend
    assert engine.count("POST", r"/threads/[^/]+/sends/[^/]+/resend") == 0
    old = call(client, "/sends/status", {"tid": t["tid"], "client_msg_id": K(1)}).json()["send"]
    assert old["state"] == "superseded" and old["superseded_by"] == k2 and "resend_until" not in old
    again = resend(client, t["tid"], K(1)).json()
    assert again["existing"] is True and again["send"]["client_msg_id"] == k2 and len([c for c in engine.calls if c["path"].endswith("/send")]) == 2
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "superseded"  # the old id stays answered, never re-sent


def test_resend_of_an_unknown_send_uses_its_own_id(client, engine, pg_owner):
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(2))
    assert resend(client, t["tid"], K(2)).json()["send"]["state"] == "accepted"
    rc = next(c for c in engine.calls if c["path"].endswith("/resend"))
    assert rc["path"] == f"/threads/{t['tid']}/sends/{K(2)}/resend" and "clientMsgId" not in rc["body"] and "previousRefusal" not in rc["body"]
    assert rc["body"]["originalAt"] == int(row(pg_owner, K(2))["created_at"].timestamp() * 1000)
    assert pg_owner.execute("SELECT attempt FROM basht_sends WHERE client_msg_id = %s", (UUID(K(2)),)).fetchone()[0] == 2


def test_a_refused_resend_of_an_unknown_send_keeps_it_unknown(client, engine, pg_owner):
    """Review I-2: the original may have been delivered; a definite refusal of the RESEND does not change that, and the legacy
    reset stays blocked."""
    call(client, "/list", {})
    engine.on("POST", SEND_RE, no_answer)
    send(client, "legacy", K(2))
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/]+)/resend", lambda c: (503, {"ok": False, "error": "busy_unknown"}))
    r = resend(client, "legacy", K(2)).json()
    assert r["resent"] is False and r["send"]["state"] == "unknown" and r["send"]["resend_refusal"] == "busy_unknown"
    assert row(pg_owner, K(2))["state"] == "unknown" and row(pg_owner, K(2))["refusal"] is None
    engine.on("POST", r"/threads/legacy/reset", lambda c: (200, {"ok": True, "at": 1, "earlier": True}))
    assert call(client, "/legacy/reset", {}).json()["detail"] == {"code": "unresolved_sends"}
    assert engine.count("POST", r"/threads/legacy/reset") == 0


def test_resend_refusals_call_nothing(client, engine, pg_owner):
    t = new_thread(client)
    send(client, t["tid"], K(1))  # accepted: never resent
    assert resend(client, t["tid"], K(1)).json()["detail"] == {"code": "resend_not_allowed", "reason": "state"}
    engine.on("POST", SEND_RE, lambda c: (413, {"ok": False, "error": "too_large"}))
    send(client, t["tid"], K(2))
    assert resend(client, t["tid"], K(2)).json()["detail"] == {"code": "resend_not_allowed", "reason": "refusal_final"}
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(3))
    assert resend(client, t["tid"], K(3), "غير ذلك").json()["detail"] == {"code": "conflict"}
    pg_owner.execute("UPDATE basht_sends SET created_at = now() - interval '25 hours' WHERE client_msg_id = %s", (UUID(K(3)),))
    assert resend(client, t["tid"], K(3)).json()["detail"] == {"code": "resend_not_allowed", "reason": "window"}
    assert resend(client, t["tid"], K(3), account=OTHER).status_code == 404
    assert engine.count("POST", r"/threads/[^/]+/sends/[^/]+/resend") == 0


def test_a_final_engine_resend_refusal_closes_the_resend_for_good(client, engine, pg_owner):
    """Review I-1: an unknown send the engine cannot reconcile (no record, no session hash) answers session_changed: the row stays
    unknown, and that resend is never offered again (resend_closed), nor sent again."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(1))
    rx = r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/]+)/resend"
    engine.on("POST", rx, lambda c: (409, {"ok": False, "error": "resend_not_allowed", "reason": "session_changed"}))
    assert resend(client, t["tid"], K(1)).json()["detail"] == {"code": "resend_not_allowed", "reason": "session_changed"}
    st = call(client, "/sends/status", {"tid": t["tid"], "client_msg_id": K(1)}).json()["send"]
    assert st["state"] == "unknown" and st["resend_closed"] == "session_changed" and "resend_until" not in st
    assert resend(client, t["tid"], K(1)).json()["detail"] == {"code": "resend_not_allowed", "reason": "closed"}
    assert engine.count("POST", rx) == 1
    # a transient engine answer leaves it open
    send(client, t["tid"], K(2))
    engine.on("POST", rx, lambda c: (409, {"ok": False, "error": "resend_not_allowed", "reason": "reconcile_incomplete"}))
    resend(client, t["tid"], K(2))
    assert "resend_until" in call(client, "/sends/status", {"tid": t["tid"], "client_msg_id": K(2)}).json()["send"]


def test_an_already_received_resend_is_reconciled(client, engine, pg_owner):
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(1))
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/]+)/resend", lambda c: (409, {"ok": False, "error": "resend_not_allowed", "reason": "already_received"}))
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/?]+)\?since=\d+", lambda c: (200, {"ok": True, "found": True, "complete": True, "wait": "ok", "boot": BOOT2}))
    r = resend(client, t["tid"], K(1)).json()
    assert r["send"]["state"] == "accepted" and r["send"]["reason"] == "already_received" and row(pg_owner, K(1))["engine_boot"] == BOOT2


def test_a_late_answer_of_the_original_call_never_touches_the_resend(client, engine, pg_owner):
    """Review I-3: original stalls -> stale -> unknown -> resend reserved (attempt 2) -> the original finally answers busy: the row
    is untouched; the resend's 202 is recorded as accepted."""
    import threading
    t = new_thread(client)
    gate, out = threading.Event(), {}

    def slow(c):
        gate.wait(10)
        return 409, {"ok": False, "error": "busy"}
    engine.on("POST", SEND_RE, slow)
    th = threading.Thread(target=lambda: out.setdefault("r", send(TestClient(app), t["tid"], K(3)).json()))
    th.start()
    for _ in range(100):
        if row(pg_owner, K(3)):
            break
        __import__("time").sleep(0.02)
    age_send(pg_owner, K(3))

    def resend_answer(c):
        gate.set()
        th.join(10)  # the original's late "busy" is written (or not) BEFORE this resend answers
        return engine.accept(c, k=c["m"]["k"], resent=True)
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/]+)/resend", resend_answer)
    r = resend(client, t["tid"], K(3)).json()
    assert out["r"]["send"]["state"] in ("unknown", "reserved")  # what the original saw: never rejected over the resend
    assert r["send"]["state"] == "accepted" and row(pg_owner, K(3))["state"] == "accepted" and row(pg_owner, K(3))["refusal"] is None


def test_the_send_call_has_an_overall_deadline(client, engine, pg_owner, monkeypatch):
    t = new_thread(client)
    monkeypatch.setattr(bt, "SEND_DEADLINE", 0.3)
    engine.on("POST", SEND_RE, lambda c: (__import__("time").sleep(1.0), engine.accept(c))[1])
    started = __import__("time").monotonic()
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "unknown"
    assert __import__("time").monotonic() - started < 0.9
    assert bt.SEND_DEADLINE < bt.RESERVE_STALE.total_seconds()


def test_abandon(client, engine, pg_owner):
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(1))
    assert call(client, "/sends/abandon", {"tid": t["tid"], "client_msg_id": K(1)}).json()["send"]["state"] == "abandoned"
    assert resend(client, t["tid"], K(1)).json()["detail"]["reason"] == "state"
    engine.on("POST", SEND_RE, engine.accept)
    send(client, t["tid"], K(2))
    assert call(client, "/sends/abandon", {"tid": t["tid"], "client_msg_id": K(2)}).json()["detail"] == {"code": "not_abandonable", "state": "accepted"}


# ── runs ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
RUN_CASES = {k: v for k, v in FIXTURE["cases"].items() if k.startswith("runs.") and v["status"] == 200 and "status" in v["body"]}


def test_a_run_is_readable_only_through_an_owned_send(client, engine, pg_owner):
    t, u = new_thread(client), new_thread(client)
    send(client, t["tid"], K(1))
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/runs/(?P<k>[^/]+)", lambda c: (200, {**RUN_CASES["runs.running"]["body"], "runId": c["m"]["k"]}))
    assert call(client, "/run", {"tid": t["tid"], "run_id": K(1)}).json()["status"] == "running"
    assert call(client, "/run", {"tid": u["tid"], "run_id": K(1)}).status_code == 404       # another thread
    assert call(client, "/run", {"tid": t["tid"], "run_id": K(2)}).status_code == 404       # no such send
    assert call(client, "/run", {"tid": t["tid"], "run_id": K(1)}, OTHER).status_code == 404  # another account
    assert call(client, "/stop", {"tid": t["tid"], "run_id": K(1)}, OTHER).status_code == 404
    assert engine.count("GET", r"/threads/[^/]+/runs/[^/]+") == 1


@pytest.mark.parametrize("name", sorted(RUN_CASES))
def test_every_recorded_run_view_settles_the_send_correctly(client, engine, pg_owner, name):
    case = RUN_CASES[name]["body"]
    t = new_thread(client)
    send(client, t["tid"], K(1))
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/runs/(?P<k>[^/]+)", lambda c: (200, {**case, "runId": c["m"]["k"]}))
    v = call(client, "/run", {"tid": t["tid"], "run_id": K(1)}).json()
    want = {"done": "done", "error": "failed", "stopped": "stopped"}.get(case["status"]) or ("interrupted" if case.get("interrupted") else "accepted")
    assert v["state"] == want == row(pg_owner, K(1))["state"], name
    assert v["status"] == case["status"] and v["text"] == case["text"]
    for api, eng in (("truncated", "truncated"), ("incomplete", "incomplete"), ("text_pending", "textPending"), ("interrupted", "interrupted")):
        assert v[api] is (case.get(eng) is True), (name, api)
    assert v["located"] is (case.get("located") is not False)
    assert (v["resumed"] is None) == (case.get("resumed") is None)
    if case.get("resumed"):
        assert v["resumed"] == {"run_id": case["resumed"]["runId"], "text": case["resumed"]["text"], "text_pending": case["resumed"]["textPending"]}


def test_an_unknown_run_under_another_engine_boot_is_interrupted_and_a_404_is_unknown(client, engine, pg_owner):
    t = new_thread(client)
    send(client, t["tid"], K(1))
    body = {**RUN_CASES["runs.queued"]["body"], "status": "unknown", "runId": K(1)}
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/runs/(?P<k>[^/]+)", lambda c: (200, {**body, "boot": BOOT}))
    assert call(client, "/run", {"tid": t["tid"], "run_id": K(1)}).json()["state"] == "accepted"  # same boot: still open
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/runs/(?P<k>[^/]+)", lambda c: (404, {"ok": False, "error": "not_found"}))
    v = call(client, "/run", {"tid": t["tid"], "run_id": K(1)}).json()
    assert (v["status"], v["located"], v["state"]) == ("unknown", False, "accepted")
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/runs/(?P<k>[^/]+)", lambda c: (200, {**body, "boot": BOOT2}))
    assert call(client, "/run", {"tid": t["tid"], "run_id": K(1)}).json()["state"] == "interrupted"
    assert engine.count("POST", SEND_RE) == 1  # interrupted is never re-sent


# ── reads and settings ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_history_state_search_model_restore_through_owned_tids(client, engine, pg_owner):
    call(client, "/list", {})
    t, hidden = new_thread(client), new_thread(client)
    pg_owner.execute("UPDATE basht_threads SET hidden_at = now() WHERE id = %s", (UUID(hex=hidden["tid"]),))
    other = {"tid": "f" * 32}
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 'other')", (OTHER, UUID(hex=other["tid"])))
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/history\?limit=50", lambda c: (200, FIXTURE["cases"]["history.rows"]["body"]))
    h = call(client, "/history", {"tid": t["tid"]}).json()
    run = FIXTURE["cases"]["history.rows"]["body"]["messages"][0]["runId"]
    assert [(m["role"], m.get("runId"), m.get("resumed", False)) for m in h["messages"]] == [("user", run, False), ("assistant", run, False),
                                                                                             ("assistant", None, True)]
    st = {t["tid"]: {"exists": True, "archived": True, "archiveReason": "age-retention", "lastActivityAt": 4102444800000, "hasActiveRun": False}}
    engine.on("GET", r"/threads/state\?tids=.*", lambda c: (200, {"ok": True, "threads": st}))
    r = call(client, "/state", {"tids": [t["tid"], hidden["tid"], other["tid"]]}).json()
    assert list(r["threads"]) == [t["tid"]] and r["threads"][t["tid"]]["archived"] is True
    assert next(c for c in engine.calls if c["path"].startswith("/threads/state"))["path"] == f"/threads/state?tids={t['tid']}"
    call(client, "/state", {"tids": [t["tid"]]})
    assert engine.count("GET", r"/threads/state\?tids=.*") == 1  # cached 15 s
    la = pg_owner.execute("SELECT last_activity_at <= now() FROM basht_threads WHERE id = %s", (UUID(hex=t["tid"]),)).fetchone()[0]
    assert la is True  # GREATEST, but never into the future
    engine.on("POST", r"/threads/search", lambda c: (200, {"ok": True, "truncated": False, "results": [
        {"tid": tid, "messageId": "msg000x", "role": "user", "at": 1, "snippet": "s"} for tid in [*c["body"]["tids"], other["tid"]]]}))
    s = call(client, "/search", {"q": "فاتورة"}).json()
    sent = next(c for c in engine.calls if c["path"] == "/threads/search")["body"]["tids"]
    assert set(sent) == {"legacy", t["tid"]} and {x["tid"] for x in s["results"]} == {"legacy", t["tid"]}
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/model", lambda c: (200, FIXTURE["cases"]["model.not_started"]["body"]))
    m = call(client, "/model/get", {"tid": t["tid"]}).json()
    assert m["started"] is False and m["model"] == {"id": None, "source": "default"}  # a new thread: the engine's default model
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/model", lambda c: (409, {"ok": False, "error": "not_started"}))
    assert call(client, "/model/set", {"tid": t["tid"], "model": "mock/echo"}).json()["detail"] == {"code": "not_started"}
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/restore", lambda c: (200, {"ok": True, "thread": c["m"]["tid"], "restored": True}))
    assert call(client, "/restore", {"tid": t["tid"]}).json() == {"tid": t["tid"], "restored": True}
    for c in engine.thread_calls():  # no call ever named the hidden or the other account's conversation
        assert hidden["tid"] not in c["path"] + json.dumps(c["body"]) and other["tid"] not in c["path"] + json.dumps(c["body"])


def test_legacy_reset_is_refused_while_a_legacy_send_is_unresolved(client, engine, pg_owner):
    call(client, "/list", {})
    engine.on("POST", SEND_RE, no_answer)
    send(client, "legacy", K(1))
    engine.on("POST", r"/threads/legacy/reset", lambda c: (200, {"ok": True, "at": 5, "earlier": False}))
    assert call(client, "/legacy/reset", {}).json()["detail"] == {"code": "unresolved_sends"}
    call(client, "/sends/abandon", {"tid": "legacy", "client_msg_id": K(1)})
    assert call(client, "/legacy/reset", {}).json() == {"at": 5, "earlier": False}
    engine.on("POST", r"/threads/legacy/reset", lambda c: (409, {"ok": False, "error": "busy", "busyThread": "a" * 32}))
    assert call(client, "/legacy/reset", {}).json()["detail"] == {"code": "busy", "busy_thread": "a" * 32}


def test_audit_never_carries_text_title_tid_or_client_msg_id(client, engine):
    audit_log.clear()
    t = new_thread(client, title="عنوان سري")
    send(client, t["tid"], K(1), "نص سري جدا")
    call(client, "/patch", {"tid": t["tid"], "pinned": True})
    dump = json.dumps(audit_log.recent(200), ensure_ascii=False)
    for secret in ("عنوان سري", "نص سري جدا", t["tid"], K(1), str(UUID(hex=t["tid"]))):
        assert secret not in dump
    assert '"kind": "t"' in dump and "basht.thread.send" in dump


# ── capabilities: an older engine ─────────────────────────────────────────────────────────────────────────────────────────────
def test_an_engine_without_the_capabilities_is_404_before_any_engine_call(client, engine, pg_owner):
    t = new_thread(client)
    engine.features = list(OLD_FEATURES)
    from app import basht_chat as bc
    bc.reset_limits()
    for path, body in (("/send", {"tid": t["tid"], "client_msg_id": K(1), "message": "x"}), ("/history", {"tid": t["tid"]}),
                       ("/list", {}), ("/create", {})):
        r = call(client, path, body)
        assert r.status_code == 404 and r.json()["detail"] == {"code": "threads_unavailable"}, path
    assert engine.thread_calls() == [] and row(pg_owner, K(1)) is None


def test_a_status_that_cannot_be_read_blocks_engine_routes_but_not_the_list(client, engine, pg_owner):
    from app import basht_chat as bc
    engine.on("GET", r"/status", no_answer)
    bc.reset_limits()
    assert call(client, "/list", {}).status_code == 200
    t = new_thread(client)
    assert send(client, t["tid"], K(1)).json()["detail"] == {"code": "basht_unavailable"}
    assert row(pg_owner, K(1)) is None and engine.thread_calls() == []


def test_an_engine_rollback_404_drops_the_cached_capabilities(client, engine, pg_owner):
    from app import basht_chat as bc
    t = new_thread(client)
    engine.on("POST", SEND_RE, lambda c: (404, {"ok": False, "error": "not_found"}))
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "unknown"  # not in the closed list: unknown, never "unsent"
    assert bc._status_cache == {}


def test_db_errors_are_503_without_detail(client, engine, monkeypatch):
    monkeypatch.setenv("APP_DATABASE_URL", "postgresql://nobody:x@127.0.0.1:1/none")
    r = call(client, "/list", {})
    assert r.status_code == 503 and r.json()["detail"] == {"code": "unavailable"}


def test_an_interrupted_legacy_send_can_be_abandoned_and_then_reset_is_allowed(client, engine, pg_owner):
    """Codex P2 (WIP 2b012ed): abandoning an interrupted send used to fail the run CHECK (503) and kept blocking the legacy reset."""
    call(client, "/list", {})
    send(client, "legacy", K(1))
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/runs/(?P<k>[^/]+)", lambda c: (200, {**RUN_CASES["runs.interrupted_resumed"]["body"], "runId": c["m"]["k"]}))
    assert call(client, "/run", {"tid": "legacy", "run_id": K(1)}).json()["state"] == "interrupted"
    engine.on("POST", r"/threads/legacy/reset", lambda c: (200, {"ok": True, "at": 5, "earlier": False}))
    assert call(client, "/legacy/reset", {}).json()["detail"] == {"code": "unresolved_sends"}
    r = call(client, "/sends/abandon", {"tid": "legacy", "client_msg_id": K(1)})
    assert r.status_code == 200 and r.json()["send"]["state"] == "abandoned" and r.json()["send"]["run_id"] == K(1)
    assert call(client, "/legacy/reset", {}).status_code == 200


def test_archive_and_hide_in_one_patch(client, engine):
    """Codex P2 (WIP 2b012ed): archived + hidden together assigned pinned_at twice (Postgres refuses: 503)."""
    t = new_thread(client)
    p = call(client, "/patch", {"tid": t["tid"], "pinned": True}).json()["thread"]
    r = call(client, "/patch", {"tid": t["tid"], "archived": True, "hidden": True, "pinned": True, "title": "اسم", "version": p["version"]})
    assert r.status_code == 200, r.text
    v = r.json()["thread"]
    assert (v["archived"], v["hidden"], v["pinned"], v["title"]) == (True, True, False, "اسم")


def test_resend_to_an_owner_archived_conversation_is_refused(client, engine, pg_owner):
    """Codex P2 (WIP 80bc2ae): /sends/resend ignored the owner's archive (kept only in Postgres): refuse it like /send does."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy"}))
    send(client, t["tid"], K(1))
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(2))
    v = call(client, "/get", {"tid": t["tid"]}).json()["thread"]["version"]
    call(client, "/patch", {"tid": t["tid"], "archived": True, "version": v})
    before = (row(pg_owner, K(1)), row(pg_owner, K(2)))
    for k in (K(1), K(2)):
        r = resend(client, t["tid"], k)
        assert r.status_code == 409 and r.json()["detail"] == {"code": "thread_archived"}
    assert (row(pg_owner, K(1)), row(pg_owner, K(2))) == before
    assert engine.count("POST", r"/threads/[^/]+/sends/[^/]+/resend") == 0


def test_resend_spends_the_shared_send_budget(client, engine, pg_owner):
    """Codex P2 (WIP 80bc2ae): a resend must consume the same 20/min as /send, and be refused the same way when it is spent."""
    from app import basht_chat as bc
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(1))
    before = row(pg_owner, K(1))
    while bc._allow_send(__import__("time").monotonic()):
        pass
    r = resend(client, t["tid"], K(1))
    blocked = send(client, t["tid"], K(2))
    assert r.status_code == blocked.status_code == 429 and r.json()["detail"] == blocked.json()["detail"] == {"code": "rate_limited"}
    assert row(pg_owner, K(1)) == before and engine.count("POST", r"/threads/[^/]+/sends/[^/]+/resend") == 0
    bc.reset_limits()
    n = len(bc._sends)
    assert resend(client, t["tid"], K(1)).json()["send"]["state"] == "accepted"
    assert len(bc._sends) == n + 1  # the resend took one slot


# ── Codex P2 (c404dcb) ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def _fill_visible(pg_owner, n: int) -> None:
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title, created_at) SELECT %s, gen_random_uuid(), 't', now() - interval '2 hours' "
                     "FROM generate_series(1, %s)", (OWNER, n))


def test_unhide_respects_the_visible_limit(client, engine, pg_owner):
    """Unhiding makes a conversation visible again: at the limit it is refused like /create (409 thread_limit), the row unchanged."""
    h = new_thread(client)
    v = call(client, "/patch", {"tid": h["tid"], "hidden": True, "version": h["version"]}).json()["thread"]
    _fill_visible(pg_owner, 500)
    before = pg_owner.execute("SELECT hidden_at, version FROM basht_threads WHERE id = %s", (UUID(hex=h["tid"]),)).fetchone()
    r = call(client, "/patch", {"tid": h["tid"], "hidden": False, "version": v["version"]})
    assert r.status_code == 409 and r.json()["detail"] == {"code": "thread_limit"}
    assert pg_owner.execute("SELECT hidden_at, version FROM basht_threads WHERE id = %s", (UUID(hex=h["tid"]),)).fetchone() == before
    assert call(client, "/create", {}).json()["detail"] == {"code": "thread_limit"}  # the same answer as /create
    pg_owner.execute("UPDATE basht_threads SET hidden_at = now() WHERE id = (SELECT id FROM basht_threads WHERE account_id = %s AND hidden_at IS NULL "
                     "AND NOT legacy LIMIT 1)", (OWNER,))
    r = call(client, "/patch", {"tid": h["tid"], "hidden": False, "version": v["version"]})
    assert r.status_code == 200 and r.json()["thread"]["hidden"] is False


def test_concurrent_create_and_unhide_at_the_last_slot(client, engine, pg_owner):
    import threading
    h = new_thread(client)
    v = call(client, "/patch", {"tid": h["tid"], "hidden": True, "version": h["version"]}).json()["thread"]
    _fill_visible(pg_owner, 499)
    start, out = threading.Barrier(2), {}

    def go(name, path, body):
        c = TestClient(app)
        start.wait(10)
        out[name] = call(c, path, body)
    ts = [threading.Thread(target=go, args=("create", "/create", {})),
          threading.Thread(target=go, args=("unhide", "/patch", {"tid": h["tid"], "hidden": False, "version": v["version"]}))]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert sorted(r.status_code for r in out.values()) == [200, 409], {k: r.text for k, r in out.items()}
    assert all(r.json()["detail"] == {"code": "thread_limit"} for r in out.values() if r.status_code == 409)
    assert pg_owner.execute("SELECT count(*) FROM basht_threads WHERE account_id = %s AND NOT legacy AND hidden_at IS NULL", (OWNER,)).fetchone()[0] == 500


def test_a_legacy_send_during_a_legacy_reset_is_busy_and_reserves_nothing(client, engine, pg_owner, monkeypatch):
    """Codex P2 (c404dcb): the reset's check and its engine call are one critical section against legacy reservations (other
    workers included): a send arriving while the engine resets is 409 busy (legacy), at once, with no row; after it, it works."""
    import threading
    call(client, "/list", {})
    seen = {}

    def engine_reset(c):
        def other_worker():
            seen["send"] = send(TestClient(app), "legacy", K(1))
            seen["row"] = row(pg_owner, K(1))
        t = threading.Thread(target=other_worker)
        t.start()
        t.join(20)
        return 200, {"ok": True, "at": 5, "earlier": False}
    engine.on("POST", r"/threads/legacy/reset", engine_reset)
    started = __import__("time").monotonic()
    assert call(client, "/legacy/reset", {}).json() == {"at": 5, "earlier": False}
    assert __import__("time").monotonic() - started < 10  # the blocked send did not wait for a lock
    assert seen["send"].status_code == 409 and seen["send"].json()["detail"] == {"code": "busy", "busy_thread": "legacy"}
    assert seen["row"] is None and engine.count("POST", SEND_RE) == 0
    assert send(client, "legacy", K(1)).json()["send"]["state"] == "accepted"  # the reset is over: the same id goes through


def test_a_committed_legacy_reservation_refuses_the_reset(client, engine, pg_owner):
    call(client, "/list", {})
    pg_owner.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256) VALUES (%s, %s, %s, %s)",
                     (OWNER, UUID(K(9)), LEGACY_ID, b"\x01" * 32))  # another worker's reservation, its engine call in flight
    engine.on("POST", r"/threads/legacy/reset", lambda c: (200, {"ok": True, "at": 5, "earlier": False}))
    assert call(client, "/legacy/reset", {}).json()["detail"] == {"code": "unresolved_sends"}
    assert engine.count("POST", r"/threads/legacy/reset") == 0


def test_a_reset_waits_for_a_reservation_in_progress_and_then_sees_it(client, engine, pg_owner, monkeypatch):
    """The reverse interleaving: a legacy send is inside its reservation transaction when the reset starts. The reset waits for its
    commit (bounded) and then refuses with unresolved_sends; the engine is never asked to reset."""
    import threading
    call(client, "/list", {})
    inside, release = threading.Event(), threading.Event()

    def hold():
        inside.set()
        release.wait(10)
    monkeypatch.setitem(bt._hooks, "before_reserve", hold)
    engine.on("POST", SEND_RE, no_answer)
    t = threading.Thread(target=lambda: send(TestClient(app), "legacy", K(3)))
    t.start()
    assert inside.wait(10)
    monkeypatch.delitem(bt._hooks, "before_reserve")
    engine.on("POST", r"/threads/legacy/reset", lambda c: (200, {"ok": True, "at": 5, "earlier": False}))
    out = {}
    r = threading.Thread(target=lambda: out.setdefault("r", call(TestClient(app), "/legacy/reset", {})))
    r.start()
    __import__("time").sleep(0.5)
    release.set()
    t.join(20)
    r.join(20)
    assert out["r"].json()["detail"] == {"code": "unresolved_sends"}
    assert engine.count("POST", r"/threads/legacy/reset") == 0


# ── review minors ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_crafted_cursor_is_400(engine):
    import base64
    c = TestClient(app, raise_server_exceptions=False)
    for j in ({"b": "active", "t": "2024-01-01T00:00:00+00:00", "i": 5}, [1], {"b": "active", "t": 5, "i": "x"}, "x"):
        cur = base64.urlsafe_b64encode(json.dumps(j).encode()).decode()
        r = call(c, "/list", {"tab": "active", "cursor": cur})
        assert r.status_code == 400 and r.json()["detail"]["reason"] == "bad_cursor", j


def test_a_bare_400_bad_request_is_unknown_a_validation_one_is_definite(client, engine, pg_owner):
    """Review M-7: the engine router's catch-all answers a bare 400 bad_request for any error it caught (not proof of "not sent")."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, lambda c: (400, {"ok": False, "error": "bad_request"}))
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "unknown"
    engine.on("POST", SEND_RE, lambda c: (400, {"ok": False, "error": "bad_request", "reason": "bad_message"}))
    assert send(client, t["tid"], K(2)).json()["send"]["state"] == "rejected"


def test_history_bad_cursor_is_400(client, engine):
    t = new_thread(client)
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/history\?limit=50&before=.*", lambda c: (400, {"ok": False, "error": "bad_request", "reason": "bad_cursor"}))
    r = call(client, "/history", {"tid": t["tid"], "before": "abcdefgh"})
    assert r.status_code == 400 and r.json()["detail"] == {"code": "bad_request", "reason": "bad_cursor"}


def test_legacy_new_with_the_flag_on_and_an_unreadable_status_is_503(client, engine):
    """Review M-1: never fail open into a legacy reset while threads may be on."""
    from app import basht_chat as bc
    engine.on("GET", r"/status", no_answer)
    engine.on("POST", r"/new", lambda c: (200, {"ok": True, "at": 1, "earlier": False}))
    bc.reset_limits()
    r = call(client, "/internal/v1/basht/new", {}, account=None)
    assert r.status_code == 503 and r.json()["detail"] == {"code": "basht_unavailable"} and engine.count("POST", r"/new") == 0


def test_events_carry_a_thread_only_for_the_owners_visible_conversations(client, engine, pg_owner):
    t, h = new_thread(client), new_thread(client)
    pg_owner.execute("UPDATE basht_threads SET hidden_at = now() WHERE id = %s", (UUID(hex=h["tid"]),))
    evs = [{"id": i + 1, "type": "chat.final", "at": 1, "thread": x} for i, x in enumerate([t["tid"], h["tid"], "a" * 32])]
    engine.on("GET", r"/events\?after=0", lambda c: (200, {"ok": True, "epoch": "abcdef", "latest": 3, "events": evs}))
    got = [e["thread"] for e in call(client, "/internal/v1/basht/events", {}).json()["events"]]
    assert got == [t["tid"], "unknown", "unknown"]
    assert [e["thread"] for e in call(client, "/internal/v1/basht/events", {}, OWNER).json()["events"]] == [t["tid"], "unknown", "unknown"]
    # B4-sec I-3: a call acting for a non-owner account is refused outright (it used to get every thread as "unknown")
    assert call(client, "/internal/v1/basht/events", {}, OTHER).status_code == 404


def test_the_scoped_transactions_are_read_committed(engine, pg_owner, monkeypatch):
    seen = []
    orig = bt._lock
    monkeypatch.setattr(bt, "_lock", lambda conn, ns, a: (seen.append(conn.execute("SHOW transaction_isolation").fetchone()[0]), orig(conn, ns, a)))
    c = TestClient(app)
    t = new_thread(c)
    send(c, t["tid"], K(1))
    assert seen and set(seen) == {"read committed"}


def test_a_late_accept_of_the_original_call_is_not_written_over_the_resend_attempt(client, engine, pg_owner):
    """Review I-3, the accepted branch: while attempt 2 is reserved, attempt 1's late 202 writes nothing; the row follows attempt 2
    (here: no answer -> unknown), and the read-only reconciliation settles it later."""
    import threading
    t = new_thread(client)
    gate, out = threading.Event(), {}
    engine.on("POST", SEND_RE, lambda c: (gate.wait(10), engine.accept(c))[1])
    th = threading.Thread(target=lambda: out.setdefault("r", send(TestClient(app), t["tid"], K(4)).json()))
    th.start()
    for _ in range(100):
        if row(pg_owner, K(4)):
            break
        __import__("time").sleep(0.02)
    age_send(pg_owner, K(4))
    seen = {}

    def resend_answer(c):
        gate.set()
        th.join(10)
        seen["row"] = row(pg_owner, K(4))  # after the original's late 202 was processed
        return no_answer(c)
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/]+)/resend", resend_answer)
    r = resend(client, t["tid"], K(4)).json()
    assert seen["row"]["state"] == "reserved" and seen["row"]["run_id"] is None
    assert r["send"]["state"] == "unknown"


# ── round-2 review (0091f66) ──────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_event_feed_without_an_account_is_filtered_for_the_approved_owner(client, engine, pg_owner, monkeypatch):
    """I-A: the web notify loop calls /events with no account: the feed's thread is the OWNER's visible conversation or "unknown";
    never another account's; no owner resolvable = "unknown"."""
    t, h = new_thread(client), new_thread(client)
    pg_owner.execute("UPDATE basht_threads SET hidden_at = now() WHERE id = %s", (UUID(hex=h["tid"]),))
    other = "f" * 32
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 'x')", (OTHER, UUID(hex=other)))
    call(client, "/list", {})
    evs = [{"id": i + 1, "type": "chat.final", "at": 1, "thread": x} for i, x in enumerate([t["tid"], h["tid"], other, "legacy"])]
    engine.on("GET", r"/events\?after=0", lambda c: (200, {"ok": True, "epoch": "abcdef", "latest": 4, "events": evs}))
    feed = lambda acct=None: [e["thread"] for e in call(client, "/internal/v1/basht/events", {}, acct).json()["events"]]  # noqa: E731
    assert feed() == [t["tid"], "unknown", "unknown", "legacy"]
    assert feed(OWNER) == [t["tid"], "unknown", "unknown", "legacy"]  # an explicit account is filtered for that account
    # B4-sec I-3: a non-owner account is refused outright, before the engine (it used to get every thread as "unknown")
    assert call(client, "/internal/v1/basht/events", {}, OTHER).status_code == 404
    monkeypatch.delenv("OWNER_ACCESS_CODE")
    assert feed() == ["unknown"] * 4
    monkeypatch.setenv("OWNER_ACCESS_CODE", "owner-code-0123456789-ABCDEFGHIJKLmnop")
    pg_owner.execute("UPDATE accounts SET disabled_at = now()")
    assert feed() == ["unknown"] * 4


@pytest.mark.parametrize("path", ["new", "same"])
def test_a_resend_whose_outcome_cannot_be_written_still_answers(client, engine, pg_owner, monkeypatch, path):
    """I-B: the engine accepted; a database error while recording must not become a 503 for a message that WAS sent."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, (lambda c: (409, {"ok": False, "error": "busy"})) if path == "new" else no_answer)
    send(client, t["tid"], K(1))
    engine.on("POST", SEND_RE, engine.accept)
    import psycopg
    real = bt._record
    monkeypatch.setattr(bt, "_record", lambda *a, **kw: (_ for _ in ()).throw(psycopg.OperationalError("db gone")))
    r = resend(client, t["tid"], K(1))
    monkeypatch.setattr(bt, "_record", real)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["recorded"] is False and j["resent"] is True and j["send"]["state"] == "accepted"
    if path == "new":
        assert j["send"]["client_msg_id"] == str(bt.successor(UUID(K(1))))


def test_a_chain_of_resends_never_extends_the_24h_window(client, engine, pg_owner):
    """M-a: the successor keeps the original message's created_at (API and trigger)."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy"}))
    send(client, t["tid"], K(1))
    pg_owner.execute("UPDATE basht_sends SET created_at = now() - interval '23 hours 59 minutes' WHERE client_msg_id = %s", (UUID(K(1)),))
    s1 = resend(client, t["tid"], K(1)).json()["send"]
    assert s1["state"] == "rejected"  # the successor was refused too
    assert row(pg_owner, s1["client_msg_id"])["created_at"] == row(pg_owner, K(1))["created_at"]
    pg_owner.execute("UPDATE basht_sends SET created_at = created_at - interval '2 minutes'")  # time passes for both
    engine.on("POST", SEND_RE, engine.accept)
    r = resend(client, t["tid"], s1["client_msg_id"])
    assert r.json()["detail"] == {"code": "resend_not_allowed", "reason": "window"}
    assert engine.count("POST", SEND_RE) == 2


def test_a_taken_successor_id_is_refused_and_the_refused_send_stays(client, engine, pg_owner):
    """M-b (probe P1): the derived id is already another send's: 409 successor_taken, nothing superseded, nothing sent."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy"}))
    send(client, t["tid"], K(1))
    engine.on("POST", SEND_RE, engine.accept)
    send(client, t["tid"], str(bt.successor(UUID(K(1)))), "other text")
    n = engine.count("POST", SEND_RE)
    for _ in range(2):
        r = resend(client, t["tid"], K(1))
        assert r.status_code == 409 and r.json()["detail"] == {"code": "resend_not_allowed", "reason": "successor_taken"}
    assert row(pg_owner, K(1))["state"] == "rejected" and engine.count("POST", SEND_RE) == n


def test_the_database_window_refusal_is_a_window_answer(client, engine, pg_owner, monkeypatch):
    """M-e: the app clock allows (here: a wider window), the database's 24 h rule refuses: 409 window, not 503; row unchanged."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(1))
    pg_owner.execute("UPDATE basht_sends SET created_at = now() - interval '25 hours' WHERE client_msg_id = %s", (UUID(K(1)),))
    monkeypatch.setattr(bt, "RESEND_WINDOW", bt.RESEND_WINDOW * 2)
    r = resend(client, t["tid"], K(1))
    assert r.status_code == 409 and r.json()["detail"] == {"code": "resend_not_allowed", "reason": "window"}
    assert row(pg_owner, K(1))["state"] == "unknown"


def test_the_attempt_cap_is_a_refusal(client, engine, pg_owner):
    """M-f: at the column's cap the resend is refused (409 attempts), never a 503."""
    t = new_thread(client)
    pg_owner.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256, state, attempt) VALUES (%s, %s, %s, %s, 'unknown', 1000)",
                     (OWNER, UUID(K(1)), UUID(hex=t["tid"]), bt.body_sha256(t["tid"], "مرحبا", [])))
    r = resend(client, t["tid"], K(1))
    assert r.status_code == 409 and r.json()["detail"] == {"code": "resend_not_allowed", "reason": "attempts"}


def test_a_reservation_is_stamped_with_its_real_time(client, engine, pg_owner, monkeypatch):
    """M-g: updated_at is when the row was reserved, not when its transaction began (the stale bound counts from it)."""
    import time
    t = new_thread(client)
    mark = {}

    def slow():
        time.sleep(0.4)
        mark["t"] = time.time()
    monkeypatch.setitem(bt._hooks, "before_reserve", slow)
    send(client, t["tid"], K(1))
    at = pg_owner.execute("SELECT extract(epoch FROM updated_at) FROM basht_sends WHERE client_msg_id = %s", (UUID(K(1)),)).fetchone()[0]
    # accepted afterwards: updated_at moved on again; the reservation itself must not be stamped before the 0.4 s wait
    assert float(at) >= mark["t"] - 0.05
    monkeypatch.setitem(bt._hooks, "after_reserve", lambda: mark.setdefault("row", pg_owner.execute(
        "SELECT extract(epoch FROM updated_at) FROM basht_sends WHERE client_msg_id = %s", (UUID(K(2)),)).fetchone()[0]))
    mark.pop("t")
    send(client, t["tid"], K(2))
    assert float(mark["row"]) >= mark["t"] - 0.05


def test_a_failed_unlock_never_masks_the_reset_result(client, engine, pg_owner, monkeypatch):
    """M-h: the reset's connection dies while it holds the lock (the server releases the lock): the engine's answer still stands."""
    call(client, "/list", {})
    engine.on("POST", r"/threads/legacy/reset", lambda c: (200, {"ok": True, "at": 5, "earlier": False}))
    monkeypatch.setitem(bt._hooks, "reset_locked", lambda: pg_owner.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND classid = %s", (bt.LOCK_LEGACY_RESET,)))
    assert call(client, "/legacy/reset", {}).json() == {"at": 5, "earlier": False}
    monkeypatch.delitem(bt._hooks, "reset_locked")
    assert send(client, "legacy", K(7)).json()["send"]["state"] == "accepted"  # the lock is gone


def test_an_existing_successor_is_read_with_the_stale_rule(engine, pg_owner):
    """M-i: a successor that crashed before its dispatch is shown `unknown` once stale, like every other read (never `reserved`)."""
    client = TestClient(app, raise_server_exceptions=False)
    t = new_thread(client)
    engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy"}))
    send(client, t["tid"], K(1))
    bt._hooks["after_reserve"] = lambda: (_ for _ in ()).throw(RuntimeError("crash"))
    assert resend(client, t["tid"], K(1)).status_code == 500
    bt._hooks.clear()
    k2 = str(bt.successor(UUID(K(1))))
    age_send(pg_owner, k2)
    again = resend(client, t["tid"], K(1)).json()
    assert again["existing"] is True and again["send"]["client_msg_id"] == k2 and again["send"]["state"] == "unknown"


def test_unhide_checks_the_version_before_the_limit(client, engine, pg_owner):
    h = new_thread(client)
    v = call(client, "/patch", {"tid": h["tid"], "hidden": True, "version": h["version"]}).json()["thread"]
    _fill_visible(pg_owner, 500)
    r = call(client, "/patch", {"tid": h["tid"], "hidden": False, "version": v["version"] - 1})
    assert r.json()["detail"] == {"code": "version_conflict", "version": v["version"]}


def test_a_lone_surrogate_in_the_text_is_400(client, engine, pg_owner):
    t = new_thread(client)
    for path in ("/send", "/sends/resend"):
        r = call(client, path, {"tid": t["tid"], "client_msg_id": K(1), "message": "a\ud800b"})
        assert r.status_code == 400 and r.json()["detail"] == {"code": "bad_request", "reason": "bad_message"}, path
    assert row(pg_owner, K(1)) is None and engine.count("POST", SEND_RE) == 0


# ── B4-sec I-1: the same-id «أرسل الآن» after an API→bridge loss, in a conversation that already had a turn ─────────────────────
RESEND_RE = r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/]+)/resend"
S1, S2 = "ab" * 32, "cd" * 32


def _real_resend_rule(engine, current: dict):
    """The engine's resend route (src/app-bridge-threads.js) for an id it has NO record of (the request never reached it): the
    session the API names is compared with the conversation's current one; none named while one exists = session_changed (BUG-5);
    the reconciliation finds nothing; then it dispatches."""
    def handler(c):
        want, cur = c["body"]["sessionSha256"], current.get(c["m"]["tid"])
        created_since = want is None and cur is not None
        if cur != want and not created_since:
            return 409, {"ok": False, "error": "resend_not_allowed", "reason": "session_changed"}
        if created_since:
            return 409, {"ok": False, "error": "resend_not_allowed", "reason": "session_changed"}
        return 202, {"ok": True, "runId": c["m"]["k"], "thread": c["m"]["tid"], "ack": "started", "boot": BOOT, "sessionSha256": cur, "resent": True}
    engine.on("POST", RESEND_RE, handler)


def _accept_with(session: str):
    return lambda c: (202, {"ok": True, "runId": c["body"]["clientMsgId"], "thread": c["m"]["tid"], "ack": "started", "boot": BOOT, "sessionSha256": session})


def test_i1_same_id_resend_after_a_lost_send_in_a_thread_with_a_turn_dispatches_once(client, engine, pg_owner):
    """D3-sameid: a thread with one accepted turn, then a send dropped between the API and the bridge (unknown, the engine never saw
    it). «أرسل الآن» names the session of the earlier accepted turn: the engine's check passes and the message runs exactly once."""
    t = new_thread(client)
    current = {t["tid"]: S1}
    engine.on("POST", SEND_RE, _accept_with(S1))
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "accepted"
    engine.on("POST", SEND_RE, no_answer)
    assert send(client, t["tid"], K(2), "الثانية").json()["send"]["state"] == "unknown"
    assert row(pg_owner, K(2))["engine_session_sha256"] is None
    _real_resend_rule(engine, current)
    r = resend(client, t["tid"], K(2), "الثانية").json()
    assert r["resent"] is True and r["send"]["state"] == "accepted", r
    rc = [c for c in engine.calls if c["path"].endswith("/resend")]
    assert len(rc) == 1 and rc[0]["body"]["sessionSha256"] == S1
    assert resend(client, t["tid"], K(2), "الثانية").json()["detail"] == {"code": "resend_not_allowed", "reason": "state"}
    assert engine.count("POST", RESEND_RE) == 1 and row(pg_owner, K(2))["engine_session_sha256"] == bytes.fromhex(S1)


def test_i1_a_thread_really_reset_since_is_still_refused(client, engine, pg_owner):
    t = new_thread(client)
    engine.on("POST", SEND_RE, _accept_with(S1))
    send(client, t["tid"], K(1))
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(2))
    _real_resend_rule(engine, {t["tid"]: S2})  # the engine replaced the conversation's session since: never resent blindly
    assert resend(client, t["tid"], K(2)).json()["detail"] == {"code": "resend_not_allowed", "reason": "session_changed"}
    assert row(pg_owner, K(2))["state"] == "unknown"
    assert [c["body"]["sessionSha256"] for c in engine.calls if c["path"].endswith("/resend")] == [S1]


def _named(engine, k: str):
    return [c["body"]["sessionSha256"] for c in engine.calls if c["path"].endswith(f"/sends/{k}/resend")]


def test_i1_only_an_earlier_first_dispatch_of_the_same_thread_names_the_session(client, engine, pg_owner):
    """Never another conversation's session, and never one learnt AFTER the lost send was reserved: a later send, a successor (it
    keeps the refused send's created_at) or a same-id resend accepted later may have seen a session that postdates a reset the lost
    send predates. Each case: the engine is asked with no session (and refuses, as before the fix)."""
    current: dict = {}
    _real_resend_rule(engine, current)
    # another conversation of the same owner had a turn: never used
    t, u = new_thread(client), new_thread(client)
    current.update({t["tid"]: S2, u["tid"]: S2})
    engine.on("POST", SEND_RE, _accept_with(S2))
    send(client, u["tid"], K(1))
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(2))
    assert resend(client, t["tid"], K(2)).json()["detail"]["reason"] == "session_changed" and _named(engine, K(2)) == [None]
    # a send accepted AFTER the lost one
    t = new_thread(client)
    current[t["tid"]] = S2
    send(client, t["tid"], K(3))
    engine.on("POST", SEND_RE, _accept_with(S2))
    send(client, t["tid"], K(4))
    assert resend(client, t["tid"], K(3)).json()["detail"]["reason"] == "session_changed" and _named(engine, K(3)) == [None]
    # a successor accepted after the lost send, although its created_at (the refused original's) is earlier
    t = new_thread(client)
    current[t["tid"]] = S2
    engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy"}))
    send(client, t["tid"], K(5))
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(6))
    engine.on("POST", SEND_RE, _accept_with(S2))
    assert resend(client, t["tid"], K(5)).json()["send"]["state"] == "accepted"
    assert resend(client, t["tid"], K(6)).json()["detail"]["reason"] == "session_changed" and _named(engine, K(6)) == [None]
    # a same-id resend accepted after the lost send (attempt 2, the original created_at)
    t = new_thread(client)
    current[t["tid"]] = None
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(7))
    send(client, t["tid"], K(8))
    current[t["tid"]] = S2  # K(7)'s resend is the conversation's first turn (no session before it): accepted, it names S2
    engine.on("POST", RESEND_RE, lambda c: (202, {"ok": True, "runId": c["m"]["k"], "thread": c["m"]["tid"], "ack": "started", "boot": BOOT, "sessionSha256": S2}))
    assert resend(client, t["tid"], K(7)).json()["send"]["state"] == "accepted" and row(pg_owner, K(7))["engine_session_sha256"] == bytes.fromhex(S2)
    _real_resend_rule(engine, current)
    assert resend(client, t["tid"], K(8)).json()["detail"]["reason"] == "session_changed" and _named(engine, K(8)) == [None]
    # the control: an earlier first dispatch of the SAME conversation does name its session
    t = new_thread(client)
    current[t["tid"]] = S1
    engine.on("POST", SEND_RE, _accept_with(S1))
    send(client, t["tid"], K(10))
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(11))
    assert resend(client, t["tid"], K(11)).json()["send"]["state"] == "accepted" and _named(engine, K(11)) == [S1]
    # another account cannot even reach the send (RLS: 404), so it never borrows a session either
    assert resend(client, t["tid"], K(11), account=OTHER).status_code == 404


def test_i1_the_latest_earlier_session_is_named(client, engine, pg_owner):
    """The engine replaced the session between two accepted turns (S1, then S2): the lost send after them names S2, the current one."""
    t = new_thread(client)
    _real_resend_rule(engine, {t["tid"]: S2})
    engine.on("POST", SEND_RE, _accept_with(S1))
    send(client, t["tid"], K(1))
    engine.on("POST", SEND_RE, _accept_with(S2))
    send(client, t["tid"], K(2))
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(3))
    assert resend(client, t["tid"], K(3)).json()["send"]["state"] == "accepted" and _named(engine, K(3)) == [S2]


@pytest.mark.parametrize("exc", [ConnectionRefusedError(111, "Connection refused")])
def test_i1_a_refused_connection_is_a_definite_not_written(client, engine, pg_owner, exc):
    """Nothing can have been written when the TCP connection itself was refused: a definite refusal (`not_written`), so «أرسل الآن»
    goes as a NEW send (a successor) — never «may have been delivered»."""
    from urllib.error import URLError
    t = new_thread(client)
    for k, err in ((K(1), URLError(exc)), (K(2), exc)):
        engine.on("POST", SEND_RE, lambda c, e=err: e)
        s = send(client, t["tid"], k).json()["send"]
        assert s["state"] == "rejected" and s["refusal"] == "not_written" and s["reason"] == "connect_refused" and "resend_until" in s, s
        assert row(pg_owner, k)["state"] == "rejected"
    engine.on("POST", SEND_RE, engine.accept)
    r = resend(client, t["tid"], K(1)).json()
    assert r["send"]["client_msg_id"] == str(bt.successor(UUID(K(1)))) and r["send"]["state"] == "accepted"


def test_i1_every_other_transport_failure_stays_unknown(client, engine, pg_owner):
    import socket
    import ssl
    from urllib.error import URLError
    t = new_thread(client)
    for n, err in enumerate((URLError("connection reset"), URLError(ConnectionResetError(104, "reset")), URLError(BrokenPipeError(32, "pipe")),
                             URLError(socket.timeout("timed out")), TimeoutError("t"), URLError(ssl.SSLError("tls")), ConnectionResetError(104, "x"),
                             URLError(OSError(113, "No route to host")), URLError(socket.gaierror(-3, "dns"))), start=1):
        engine.on("POST", SEND_RE, lambda c, e=err: e)
        s = send(client, t["tid"], K(n)).json()["send"]
        assert s["state"] == "unknown" and "refusal" not in s, (err, s)
    # the resend of an unknown send hitting a refused connection: a refusal of the RESEND only, the original stays unknown
    engine.on("POST", RESEND_RE, lambda c: URLError(ConnectionRefusedError(111, "refused")))
    r = resend(client, t["tid"], K(1)).json()
    assert r["resent"] is False and r["send"]["state"] == "unknown" and r["send"]["resend_refusal"] == "not_written"


# ── B4-sec M-1: an oversize photo is a definite 413, and no 422 ever echoes what was sent ─────────────────────────────────────────
def test_m1_a_photo_over_the_thread_limit_is_a_small_413_and_leaves_no_row(client, engine, pg_owner):
    t = new_thread(client)
    data = "QUFB" * 2_500_000  # 10,000,000 base64 chars = 7.5 MB decoded: over the write link's 6 MiB
    for path in ("/send", "/sends/resend"):
        r = call(client, path, {"tid": t["tid"], "client_msg_id": K(1), "message": "صورة", "images": [{"mime": "image/jpeg", "data": data}]})
        assert r.status_code == 413 and r.json()["detail"] == {"code": "too_large", "reason": "image_too_large"}, (path, r.status_code, r.text[:200])
        assert len(r.content) < 1024
    assert row(pg_owner, K(1)) is None and engine.count("POST", SEND_RE) == 0


def test_m1_no_422_echoes_the_input(client, engine, pg_owner):
    t = new_thread(client)
    secret = "SECRETINPUT" * 5
    for path, body in (("/send", {"tid": t["tid"], "client_msg_id": secret, "message": "x"}),
                       ("/create", {"title": secret * 5}),
                       ("/send", {"tid": t["tid"], "client_msg_id": K(2), "message": "x", "images": [{"mime": secret, "data": "AAAA"}]}),
                       ("/send", {"tid": t["tid"], "client_msg_id": K(2), "message": {"nested": secret}})):
        r = call(client, path, body)
        assert r.status_code == 422, (path, r.status_code)
        assert secret not in r.text and all("input" not in e for e in r.json()["detail"]), r.text[:300]
        assert all({"type", "loc", "msg"} <= set(e) for e in r.json()["detail"])
    # the legacy routes too (app-wide)
    r = call(client, "/internal/v1/basht/send", {"message": secret * 1000})
    assert r.status_code == 422 and secret not in r.text


# ── B4-sec M-3: a title with nothing visible in it ───────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("title", ["\u200f", "\u200b\u200f ", "\u2066\u2069", " \ufeff ", "\u202e", "\u00a0\u200d\u00a0", "\u180e", "\u200b \u200f"])
def test_m3_a_title_of_only_format_and_space_characters_is_refused(client, engine, pg_owner, title):
    r = call(client, "/create", {"title": title})
    assert r.status_code == 400 and r.json()["detail"] == {"code": "bad_request", "reason": "bad_title"}, repr(title)
    t = new_thread(client)
    r = call(client, "/patch", {"tid": t["tid"], "title": title, "version": t["version"]})
    assert r.status_code == 400 and r.json()["detail"]["reason"] == "bad_title"
    assert pg_owner.execute("SELECT count(*) FROM basht_threads WHERE title = %s", (" ".join(title.split()),)).fetchone()[0] == 0


# B4-sec m-2: every probe character that shows nothing: each Default_Ignorable_Code_Point range (both ends), combining marks (Mn,
# Me), the Hangul fillers and the Braille blank
INVISIBLE_PROBES = [0x00AD, 0x034F, 0x061C, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180E, 0x180F, 0x200B, 0x200F, 0x202A, 0x202E,
                    0x2060, 0x2064, 0x2065, 0x2066, 0x206F, 0x3164, 0xFE00, 0xFE0F, 0xFEFF, 0xFFA0, 0xFFF0, 0xFFF8, 0x1BCA0, 0x1BCA3,
                    0x1D173, 0x1D17A, 0xE0000, 0xE0001, 0xE0020, 0xE007F, 0xE0100, 0xE01EF, 0xE0FFF,
                    0x0300, 0x0301, 0x064B, 0x0670, 0x05B0, 0x20DD, 0x0488, 0x2800,
                    0xFFF9, 0xFFFB]  # the last two: format characters (Cf) that are not Default_Ignorable


@pytest.mark.parametrize("cp", INVISIBLE_PROBES, ids=[f"U+{c:04X}" for c in INVISIBLE_PROBES])
def test_m2_a_title_of_one_invisible_character_is_refused(client, engine, pg_owner, cp):
    for title in (chr(cp), f" {chr(cp)} {chr(cp)} ", chr(cp) + "\u200f"):
        r = call(client, "/create", {"title": title})
        assert r.status_code == 400 and r.json()["detail"] == {"code": "bad_request", "reason": "bad_title"}, (hex(cp), r.text[:200])
    assert not bt.visible_char(chr(cp))


def test_m2_a_visible_character_with_marks_is_enough(client, engine, pg_owner):
    for title in ("e\u0301", "مَرْحَبًا", "\u2800a", "\u3164ب", "\u20dd1", "x\ufe0f"):
        assert new_thread(client, title=title)["title"] == title


def test_m3_visible_titles_with_marks_are_stored_as_typed(client, engine, pg_owner):
    for title in ("\u200fمرحبا", "a\u200b", "\u202eabc", "\U0001f600"):
        assert new_thread(client, title=title)["title"] == title


# ── B4-sec I-1 follow-up: the first turn's session, from the run view (engine follow-up a) ───────────────────────────────────────
RUN_RE = r"/threads/(?P<tid>[^/]+)/runs/(?P<k>[^/]+)"


def _run_view(session, **over):
    return lambda c: (200, {"ok": True, "runId": c["m"]["k"], "thread": c["m"]["tid"], "status": "done", "text": "تم", "boot": BOOT,
                            "sessionSha256": session, **over})


def test_i1_a_one_turn_thread_resends_with_the_session_its_run_view_named(client, engine, pg_owner):
    """The first send of a new conversation answers 202 with sessionSha256 null (the session appears after the ack); its run view
    names it once the run ended. Stored on that send, it lets a lost second send be resent with the SAME id, once."""
    t = new_thread(client)
    engine.on("POST", SEND_RE, _accept_with(None))
    assert send(client, t["tid"], K(1)).json()["send"]["state"] == "accepted"
    assert row(pg_owner, K(1))["engine_session_sha256"] is None
    engine.on("GET", RUN_RE, _run_view(S1))
    assert call(client, "/run", {"tid": t["tid"], "run_id": K(1)}).json()["state"] == "done"
    assert row(pg_owner, K(1))["engine_session_sha256"] == bytes.fromhex(S1)
    engine.on("POST", SEND_RE, no_answer)
    send(client, t["tid"], K(2))
    _real_resend_rule(engine, {t["tid"]: S1})
    r = resend(client, t["tid"], K(2)).json()
    assert r["resent"] is True and r["send"]["state"] == "accepted" and _named(engine, K(2)) == [S1]


@pytest.mark.parametrize("over", [{"sessionSha256": "AB" * 32}, {"sessionSha256": "ab" * 31}, {"sessionSha256": 7}, {"sessionSha256": None},
                                  {"runId": K(9)}, {"thread": "f" * 32}, {"ok": False}, {"sessionSha256": "ab" * 32 + "\n"}])
def test_i1_the_run_view_session_is_taken_only_well_formed_and_for_this_run(client, engine, pg_owner, over):
    t = new_thread(client)
    engine.on("POST", SEND_RE, _accept_with(None))
    send(client, t["tid"], K(1))
    engine.on("GET", RUN_RE, lambda c: (200, {"ok": True, "runId": c["m"]["k"], "thread": c["m"]["tid"], "status": "done", "text": "x", "boot": BOOT,
                                              "sessionSha256": S1, **over}))
    call(client, "/run", {"tid": t["tid"], "run_id": K(1)})
    assert row(pg_owner, K(1))["engine_session_sha256"] is None, over


def test_i1_the_run_view_never_overwrites_a_known_session_and_an_older_engine_changes_nothing(client, engine, pg_owner):
    t = new_thread(client)
    engine.on("POST", SEND_RE, _accept_with(S1))
    send(client, t["tid"], K(1))
    engine.on("GET", RUN_RE, _run_view(S2))
    call(client, "/run", {"tid": t["tid"], "run_id": K(1)})
    assert row(pg_owner, K(1))["engine_session_sha256"] == bytes.fromhex(S1)
    engine.on("POST", SEND_RE, _accept_with(None))
    send(client, t["tid"], K(2))
    engine.on("GET", RUN_RE, lambda c: (200, {"ok": True, "runId": c["m"]["k"], "thread": c["m"]["tid"], "status": "done", "text": "x", "boot": BOOT}))
    assert call(client, "/run", {"tid": t["tid"], "run_id": K(2)}).json()["state"] == "done"
    assert row(pg_owner, K(2))["engine_session_sha256"] is None
    # another thread's run view of the same run id cannot reach this send at all (run ownership: 404)
    u = new_thread(client)
    engine.on("GET", RUN_RE, _run_view(S2))
    assert call(client, "/run", {"tid": u["tid"], "run_id": K(2)}).status_code == 404
    assert row(pg_owner, K(2))["engine_session_sha256"] is None


def test_m4_a_reservation_s_created_at_is_the_real_time_it_was_made(client, engine, pg_owner):
    """B4-sec m-4: created_at is taken when the row is inserted (under LOCK_SEND), not at the transaction's start: a reservation
    that waited inside its transaction is never dated before a send made while it waited (the order _session_before relies on)."""
    t = new_thread(client)
    marks = []

    def wait_then_mark():
        import time as _t
        _t.sleep(0.3)
        marks.append(pg_owner.execute("SELECT clock_timestamp()").fetchone()[0])
    bt._hooks["before_reserve"] = wait_then_mark
    try:
        send(client, t["tid"], K(1))
    finally:
        bt._hooks.clear()
    r = row(pg_owner, K(1))
    assert r["created_at"] >= marks[0], (r["created_at"], marks[0])
    assert pg_owner.execute("SELECT created_at <= updated_at FROM basht_sends WHERE client_msg_id = %s", (UUID(K(1)),)).fetchone()[0] is True


# ── PR #72 (Codex P2): a cached "idle" never outlives a busy refusal or a dispatch ────────────────────────────────────────────────
STATE_RE = r"/threads/state\?tids=.*"


def _engine_state(engine, flag: dict):
    engine.on("GET", STATE_RE, lambda c: (200, {"ok": True, "threads": {t: {"exists": True, "archived": False, "lastActivityAt": 1,
                                                                            "hasActiveRun": flag["run"]} for t in c["path"].split("=", 1)[1].split(",")}}))


@pytest.mark.parametrize("how", ["engine_busy", "in_flight", "accepted", "resend_busy"])
def test_pr72_the_state_cache_is_dropped_when_a_send_is_dispatched_or_refused_busy(client, engine, pg_owner, how):
    t = new_thread(client)
    flag = {"run": False}
    _engine_state(engine, flag)
    if how == "resend_busy":
        engine.on("POST", SEND_RE, no_answer)
        send(client, t["tid"], K(5))
    first = call(client, "/state", {"tids": [t["tid"]]}).json()["threads"][t["tid"]]
    assert first["has_active_run"] is False and first["age_ms"] == 0
    import time as _t
    _t.sleep(0.06)
    again = call(client, "/state", {"tids": [t["tid"]]}).json()["threads"][t["tid"]]
    assert 50 <= again["age_ms"] < 15_000 and engine.count("GET", STATE_RE) == 1  # served from the 15 s cache, and says how old it is
    flag["run"] = True  # another device's turn starts in t
    if how == "engine_busy":
        engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy", "busyThread": t["tid"]}))
        assert send(client, t["tid"], K(1)).json()["send"]["refusal"] == "busy"
    elif how == "in_flight":
        pg_owner.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256) VALUES (%s, %s, %s, %s)",
                         (OWNER, UUID(K(9)), UUID(hex=t["tid"]), b"\x01" * 32))
        assert send(client, t["tid"], K(1)).json()["detail"] == {"code": "busy", "busy_thread": t["tid"]}
    elif how == "accepted":
        engine.on("POST", SEND_RE, engine.accept)
        assert send(client, t["tid"], K(1)).json()["send"]["state"] == "accepted"
    else:
        engine.on("POST", RESEND_RE, lambda c: (409, {"ok": False, "error": "busy", "busyThread": t["tid"]}))
        assert resend(client, t["tid"], K(5)).json()["send"]["resend_refusal"] == "busy"
    now = call(client, "/state", {"tids": [t["tid"]]}).json()["threads"][t["tid"]]
    assert now["has_active_run"] is True and now["age_ms"] == 0 and engine.count("GET", STATE_RE) == 2, (how, now)


def test_pr72_a_busy_refusal_naming_another_thread_drops_that_thread_s_cached_state(client, engine, pg_owner):
    t, u = new_thread(client), new_thread(client)
    flag = {"run": False}
    _engine_state(engine, flag)
    call(client, "/state", {"tids": [u["tid"]]})
    flag["run"] = True
    engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy", "busyThread": u["tid"]}))
    send(client, t["tid"], K(1))
    assert call(client, "/state", {"tids": [u["tid"]]}).json()["threads"][u["tid"]]["has_active_run"] is True
