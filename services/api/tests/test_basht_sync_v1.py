"""B6-3: what the app's multi-device sync relies on, proved against the existing API (no behaviour change):
  - the same clientMsgId sent twice (or from two devices) is ONE engine dispatch with ONE run id, and sends keep their order;
  - every chat event of the live feed names its conversation (`thread`), for the owner's own visible conversations only;
  - the feed's `epoch` is passed through untouched, so a new engine boot (a new epoch) is visible to the app;
  - the `sync_v1` capability exists only with BASHT_SYNC=on and an engine that advertises per-conversation events."""
from __future__ import annotations

import threading
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app import basht_chat as bc
from app.main import app
from tests.basht_threads_support import ALL_FEATURES, OWNER, K, call, new_thread, row, send, threads_env  # noqa: F401 - fixture

SEND_RE = r"/threads/(?P<tid>[^/]+)/send"
EVENTS = "/internal/v1/basht/events"


@pytest.fixture
def client(threads_env):
    return TestClient(app)


@pytest.fixture
def engine(threads_env):
    return threads_env


# ── clientMsgId idempotency ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_same_client_msg_id_twice_is_one_dispatch_and_one_run(client, engine, pg_owner):
    t = new_thread(client)
    a = send(client, t["tid"], K(1)).json()
    b = send(client, t["tid"], K(1)).json()
    assert "existing" not in a and b["existing"] is True  # the second answer is the stored one, flagged
    assert a["send"]["run_id"] == b["send"]["run_id"] == K(1) and a["send"]["state"] == b["send"]["state"] == "accepted"
    assert engine.count("POST", SEND_RE) == 1
    assert pg_owner.execute("SELECT count(*) FROM basht_sends WHERE client_msg_id = %s", (UUID(K(1)),)).fetchone()[0] == 1


def test_two_devices_sending_the_same_id_at_once_dispatch_once(client, engine, pg_owner):
    t = new_thread(client)
    started, release = threading.Event(), threading.Event()

    def slow(c):
        started.set()
        release.wait(5)
        return engine.accept(c)
    engine.on("POST", SEND_RE, slow)
    out: dict[str, dict] = {}

    def device(name: str):
        out[name] = send(TestClient(app), t["tid"], K(2)).json()
    first = threading.Thread(target=device, args=("a",))
    first.start()
    assert started.wait(5)
    device("b")                       # the second device while the first call is in the engine: the stored reservation, no second call
    release.set()
    first.join(10)
    assert engine.count("POST", SEND_RE) == 1
    assert out["b"]["existing"] is True and out["b"]["send"]["state"] == "reserved" and "run_id" not in out["b"]["send"]
    assert row(pg_owner, K(2))["state"] == "accepted" and out["a"]["send"]["run_id"] == K(2)


def test_sends_keep_their_order(client, engine, pg_owner):
    t = new_thread(client)
    for i in (1, 2, 3):
        assert send(client, t["tid"], K(i), f"m{i}").json()["send"]["state"] == "accepted"
    times = [row(pg_owner, K(i))["created_at"] for i in (1, 2, 3)]
    assert times == sorted(times) and len(set(times)) == 3
    assert [c["body"]["clientMsgId"] for c in engine.calls if c["path"].endswith("/send")] == [K(1), K(2), K(3)]


# ── the live feed: thread and epoch ─────────────────────────────────────────────────────────────────────────────────────────────
def feed(client, engine, events, epoch="abcdef", account=OWNER):
    engine.on("GET", r"/events\?after=0", lambda c: (200, {"ok": True, "epoch": epoch, "latest": len(events), "events": events}))
    return call(client, EVENTS, {}, account).json()


def test_every_chat_event_names_its_conversation(client, engine):
    t = new_thread(client)
    call(client, "/list", {})
    evs = [{"id": 1, "type": "chat.final", "at": 1, "thread": t["tid"]}, {"id": 2, "type": "chat.error", "at": 2, "thread": "legacy"},
           {"id": 3, "type": "chat.final", "at": 3},                                  # an engine event without a thread (not an app conversation)
           {"id": 4, "type": "chat.final", "at": 4, "thread": "Not-A-Tid"}, {"id": 5, "type": "chat.final", "at": 5, "thread": 7}]
    got = feed(client, engine, evs)["events"]
    assert [e["type"] for e in got] == ["chat.final", "chat.error", "chat.final", "chat.final", "chat.final"]
    assert all("thread" in e for e in got)
    assert [e["thread"] for e in got] == [t["tid"], "legacy", None, "unknown", "unknown"]


def test_a_conversation_that_is_not_the_owners_is_never_named(client, engine, pg_owner):
    mine = new_thread(client)
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 'x')", ("0bbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", UUID(hex="d" * 32)))
    got = feed(client, engine, [{"id": 1, "type": "chat.final", "at": 1, "thread": "d" * 32}, {"id": 2, "type": "chat.final", "at": 2, "thread": mine["tid"]}])["events"]
    assert [e["thread"] for e in got] == ["unknown", mine["tid"]]


def test_the_epoch_is_passed_through_and_a_new_boot_shows(client, engine):
    assert feed(client, engine, [], epoch="aaaaaa111111")["epoch"] == "aaaaaa111111"
    assert feed(client, engine, [], epoch="bbbbbb222222")["epoch"] == "bbbbbb222222"   # the engine restarted: another epoch, nothing cached here
    assert feed(client, engine, [], epoch="NOT-HEX!")["epoch"] is None                  # never a value that is not an epoch


def test_the_feed_answers_next_after_so_a_device_can_resume(client, engine):
    j = feed(client, engine, [{"id": 7, "type": "chat.final", "at": 1, "thread": "legacy"}])
    assert j["next_after"] == 7 and j["available"] is True


# ── the capability ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def status(client) -> dict:
    return call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()


def test_sync_v1_needs_its_flag_and_per_conversation_events(client, engine, monkeypatch):
    assert status(client)["capabilities"]["sync_v1"] is False
    for v in ("ON", "1", "true", "on "):
        monkeypatch.setenv("BASHT_SYNC", v)
        assert status(client)["capabilities"]["sync_v1"] is False, v
    monkeypatch.setenv("BASHT_SYNC", "on")
    assert status(client)["capabilities"]["sync_v1"] is True
    engine.features = [f for f in ALL_FEATURES if f != "events.thread.v1"]
    bc.reset_limits()
    assert status(client)["capabilities"]["sync_v1"] is False
