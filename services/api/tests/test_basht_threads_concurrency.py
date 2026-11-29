"""B4 (P2-B4-2): races between concurrent requests, on a real PostgreSQL, through the real routes, each request on its own HTTP
client and database connection (as separate API workers would be). Nothing here relies on an in-process lock of the API: every
guarantee comes from the database (unique keys + INSERT ... ON CONFLICT, row locks, advisory transaction locks, the pin trigger)."""
from __future__ import annotations

import threading
import time
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app import basht_threads as bt
from app.main import app
from tests.basht_threads_support import OTHER, OWNER, K, call, new_thread, no_answer, row, send, threads_env  # noqa: F401 - fixture

SEND_RE = r"/threads/(?P<tid>[^/]+)/send"
RESEND_RE = r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/]+)/resend"


def parallel(n: int, fn) -> list:
    out: list = [None] * n
    start = threading.Barrier(n)

    def run(i):
        c = TestClient(app)
        start.wait(10)
        out[i] = fn(i, c)
    ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    return out


def slow_accept(engine, seconds: float):
    def h(c):
        time.sleep(seconds)
        return engine.accept(c)
    return h


def meet_in_reservation(monkeypatch, n: int = 2, wait: float = 1.0) -> None:
    """Every request that reaches the point just before the INSERT waits (up to `wait`) for the others to get there too. With the
    API's per-account lock only one can be there at a time, so the wait times out; without it they all meet and race."""
    meet = threading.Barrier(n)

    def hook():
        try:
            meet.wait(wait)
        except threading.BrokenBarrierError:
            pass
    monkeypatch.setitem(bt._hooks, "before_reserve", hook)


def test_identical_concurrent_sends_make_exactly_one_engine_call(threads_env, pg_owner):
    engine = threads_env
    t = new_thread(TestClient(app))
    engine.on("POST", SEND_RE, slow_accept(engine, 0.5))
    res = parallel(8, lambda i, c: send(c, t["tid"], K(1)))
    assert all(r.status_code == 200 for r in res), [r.text for r in res]
    assert {r.json()["send"]["state"] for r in res} <= {"reserved", "accepted"}
    assert engine.count("POST", SEND_RE) == 1
    assert row(pg_owner, K(1))["state"] == "accepted"


def test_identical_concurrent_sends_are_single_even_without_the_api_lock(threads_env, pg_owner, monkeypatch):
    """The unique key alone (INSERT ... ON CONFLICT DO NOTHING, dispatch only for the inserted row) keeps one dispatch, even if two
    requests pass every check at the same moment (e.g. a worker of an older build without the lock)."""
    engine = threads_env
    t = new_thread(TestClient(app))
    engine.on("POST", SEND_RE, slow_accept(engine, 0.3))
    monkeypatch.setattr(bt, "_lock", lambda *a: None)
    meet_in_reservation(monkeypatch, 4, 2.0)
    res = parallel(4, lambda i, c: send(c, t["tid"], K(1)))
    assert all(r.status_code == 200 for r in res), [r.text for r in res]
    assert engine.count("POST", SEND_RE) == 1


def test_different_concurrent_sends_respect_the_one_run_cap_without_double_dispatch(threads_env, pg_owner, monkeypatch):
    engine = threads_env
    c0 = TestClient(app)
    a, b = new_thread(c0), new_thread(c0)
    engine.on("POST", SEND_RE, slow_accept(engine, 1.5))
    meet_in_reservation(monkeypatch)
    res = parallel(2, lambda i, c: send(c, (a, b)[i]["tid"], K(10 + i)))
    codes = sorted(r.status_code for r in res)
    assert codes == [200, 409], [r.text for r in res]
    busy = next(r for r in res if r.status_code == 409).json()["detail"]
    assert busy["code"] == "busy" and busy["busy_thread"] in (a["tid"], b["tid"])
    assert engine.count("POST", SEND_RE) == 1
    assert sorted(x is None for x in (row(pg_owner, K(10)), row(pg_owner, K(11)))) == [False, True]  # the refused one left no row


def test_many_different_sends_at_once_dispatch_one(threads_env, pg_owner, monkeypatch):
    engine = threads_env
    c0 = TestClient(app)
    ts = [new_thread(c0) for _ in range(6)]
    engine.on("POST", SEND_RE, slow_accept(engine, 1.5))
    meet_in_reservation(monkeypatch, 6, 0.5)
    res = parallel(6, lambda i, c: send(c, ts[i]["tid"], K(20 + i)))
    assert sorted(r.status_code for r in res) == [200] + [409] * 5
    assert engine.count("POST", SEND_RE) == 1


def test_concurrent_resends_of_one_unknown_send_make_one_engine_call(threads_env, pg_owner):
    engine = threads_env
    c0 = TestClient(app)
    t = new_thread(c0)
    engine.on("POST", SEND_RE, no_answer)
    assert send(c0, t["tid"], K(1)).json()["send"]["state"] == "unknown"
    engine.on("POST", RESEND_RE, lambda c: (time.sleep(0.5), engine.accept(c, k=c["m"]["k"], resent=True))[1])
    res = parallel(5, lambda i, c: call(c, "/sends/resend", {"tid": t["tid"], "client_msg_id": K(1), "message": "مرحبا"}))
    ok = [r for r in res if r.status_code == 200]
    assert len(ok) == 1 and ok[0].json()["resent"] is True, [r.text for r in res]
    assert all(r.json()["detail"]["code"] in ("resend_not_allowed", "busy") for r in res if r.status_code != 200)
    assert engine.count("POST", RESEND_RE) == 1


def test_owner_and_other_racing_for_the_legacy_conversation(threads_env, pg_owner):
    res = parallel(6, lambda i, c: call(c, "/list", {}, (OWNER, OTHER)[i % 2]))
    assert [r.status_code for r in res] == [200, 404] * 3, [r.text for r in res]
    assert pg_owner.execute("SELECT account_id FROM basht_threads WHERE legacy").fetchall() == [(OWNER,)]
    for r in res[::2]:
        assert len([t for t in r.json()["threads"] if t["legacy"]]) == 1


def test_concurrent_pins_from_two_devices_never_exceed_five(threads_env, pg_owner):
    c0 = TestClient(app)
    ts = [new_thread(c0) for _ in range(8)]
    for t in ts[:4]:
        assert call(c0, "/patch", {"tid": t["tid"], "pinned": True}).status_code == 200
    res = parallel(4, lambda i, c: call(c, "/patch", {"tid": ts[4 + i]["tid"], "pinned": True}))
    assert sorted(r.status_code for r in res) == [200, 409, 409, 409]
    assert pg_owner.execute("SELECT count(*) FROM basht_threads WHERE pinned_at IS NOT NULL").fetchone()[0] == 5


@pytest.mark.parametrize("n", [3])
def test_concurrent_creates_with_one_tid_make_one_thread(threads_env, pg_owner, n):
    res = parallel(n, lambda i, c: call(c, "/create", {"tid": "d" * 32}))
    assert all(r.status_code == 200 for r in res)
    assert sorted(r.json()["created"] for r in res) == [False] * (n - 1) + [True]
    assert pg_owner.execute("SELECT count(*) FROM basht_threads WHERE id = %s", (UUID(hex="d" * 32),)).fetchone()[0] == 1


def test_concurrent_resends_of_a_refused_send_make_one_successor_and_one_dispatch(threads_env, pg_owner):
    """Review I-1: a refused send's resend is a NEW send; clicking it on two devices at once still dispatches exactly once."""
    engine = threads_env
    c0 = TestClient(app)
    t = new_thread(c0)
    engine.on("POST", SEND_RE, lambda c: (409, {"ok": False, "error": "busy"}))
    assert send(c0, t["tid"], K(1)).json()["send"]["state"] == "rejected"
    engine.on("POST", SEND_RE, slow_accept(engine, 0.5))
    res = parallel(5, lambda i, c: call(c, "/sends/resend", {"tid": t["tid"], "client_msg_id": K(1), "message": "مرحبا"}))
    k2 = str(bt.successor(UUID(K(1))))
    assert all(r.status_code in (200, 409) for r in res), [r.text for r in res]
    assert {r.json()["send"]["client_msg_id"] for r in res if r.status_code == 200} == {k2}
    assert engine.count("POST", SEND_RE) == 2  # the refused original + ONE successor
    assert pg_owner.execute("SELECT count(*) FROM basht_sends WHERE supersedes = %s", (UUID(K(1)),)).fetchone()[0] == 1
