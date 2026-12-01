"""B6-2: the read state API (POST /internal/v1/basht/threads/read, `unread` / `last_read_at` in the list, the `read_state` capability),
end to end: signed call with an account -> FastAPI -> real PostgreSQL (runtime role, RLS, migration 0008)."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.audit import audit_log
from app.main import app
from tests.basht_threads_support import ALL_FEATURES, OTHER, OWNER, call, new_thread, threads_env  # noqa: F401 - fixture


@pytest.fixture
def client(threads_env):
    return TestClient(app)


@pytest.fixture
def on(client, monkeypatch):
    """Read state on, and the one-time backfill of the account already done (by a first list call), so the conversations a test creates
    next start with no read mark, like a conversation created after the flag was switched on."""
    monkeypatch.setenv("BASHT_READ_STATE", "on")
    assert call(client, "/list", {}).status_code == 200


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def by_tid(client, tab: str = "active") -> dict[str, dict]:
    return {t["tid"]: t for t in call(client, "/list", {"tab": tab}).json()["threads"]}


def activity(pg_owner, tid: str, when: datetime) -> None:
    pg_owner.execute("UPDATE basht_threads SET last_activity_at = %s WHERE id = %s",
                     (when, UUID("6c656761-6379-4000-8000-000000000000") if tid == "legacy" else UUID(hex=tid)))


# ── flag off: exactly what it was ───────────────────────────────────────────────────────────────────────────────────────────────
def test_with_the_flag_off_the_route_is_404_and_the_list_has_no_new_fields(client, pg_owner):
    t = new_thread(client)
    r = call(client, "/read", {"tid": t["tid"]})  # BASHT_READ_STATE unset
    assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found"}
    item = by_tid(client)[t["tid"]]
    assert "unread" not in item and set(item) == {"tid", "legacy", "title", "title_source", "pinned", "pinned_at", "archived", "archived_at", "hidden",
                                                  "hidden_at", "last_activity_at", "last_read_at", "created_at", "version"}
    assert pg_owner.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == 0


def test_the_flag_needs_the_exact_value_on(client, monkeypatch):
    t = new_thread(client)
    for v in ("ON", "1", "true", "on "):
        monkeypatch.setenv("BASHT_READ_STATE", v)
        assert call(client, "/read", {"tid": t["tid"]}).status_code == 404, v


def test_the_read_state_flag_alone_does_not_open_the_route_without_threads(client, on, monkeypatch):
    t = new_thread(client)
    monkeypatch.setenv("BASHT_THREADS", "off")
    assert call(client, "/read", {"tid": t["tid"]}).status_code == 404


def test_the_route_is_unsigned_401(client, on):
    assert client.post("/internal/v1/basht/threads/read", json={"tid": "legacy"}).status_code == 401


# ── the list: unread / last_read_at ─────────────────────────────────────────────────────────────────────────────────────────────
def test_unread_follows_activity_and_reads(client, on, pg_owner):
    t = new_thread(client)
    assert call(client, "/list", {}).json()["threads"]  # the legacy row is claimed
    items = by_tid(client)
    assert items[t["tid"]]["unread"] is False and items[t["tid"]]["last_read_at"] is None   # empty: read
    assert items["legacy"]["unread"] is False                                                # the legacy conversation is covered too
    now = datetime.now(timezone.utc)
    activity(pg_owner, t["tid"], now - timedelta(minutes=5))
    activity(pg_owner, "legacy", now + timedelta(seconds=1))  # the legacy row was marked read when the account was backfilled: newer activity only
    pg_owner.execute("UPDATE basht_threads SET created_at = now() - interval '1 day' WHERE account_id = %s", (OWNER,))
    items = by_tid(client)
    assert items[t["tid"]]["unread"] is True and items["legacy"]["unread"] is True            # never read + activity = unread
    r = call(client, "/read", {"tid": t["tid"]})
    assert r.status_code == 200 and r.json()["unread"] is False and r.json()["tid"] == t["tid"]
    assert abs(r.json()["last_read_at"] - ms(now)) < 60_000
    items = by_tid(client)
    assert items[t["tid"]]["unread"] is False and items[t["tid"]]["last_read_at"] == r.json()["last_read_at"]
    assert items["legacy"]["unread"] is True                                                  # only the one that was read
    activity(pg_owner, t["tid"], datetime.now(timezone.utc) + timedelta(seconds=1))
    assert by_tid(client)[t["tid"]]["unread"] is True                                         # new activity after the read
    time.sleep(1.1)
    assert call(client, "/read", {"tid": "legacy"}).json()["unread"] is False
    assert by_tid(client)["legacy"]["unread"] is False


def test_an_upto_mark_taken_from_last_activity_clears_it_even_in_milliseconds(client, on, pg_owner):
    t = new_thread(client)
    pg_owner.execute("UPDATE basht_threads SET created_at = now() - interval '1 day', last_activity_at = now() - interval '1 hour' + interval '123456 microseconds' "
                     "WHERE id = %s", (UUID(hex=t["tid"]),))
    item = by_tid(client)[t["tid"]]
    assert item["unread"] is True
    r = call(client, "/read", {"tid": t["tid"], "upto_ms": item["last_activity_at"]})  # the millisecond the app saw
    assert r.json()["unread"] is False and r.json()["last_read_at"] == item["last_activity_at"]
    assert by_tid(client)[t["tid"]]["unread"] is False


def test_an_older_upto_never_moves_the_mark_back_and_a_later_one_is_clamped_to_now(client, on, pg_owner):
    t = new_thread(client)
    pg_owner.execute("UPDATE basht_threads SET created_at = now() - interval '2 days' WHERE id = %s", (UUID(hex=t["tid"]),))
    first = call(client, "/read", {"tid": t["tid"]}).json()["last_read_at"]
    older = call(client, "/read", {"tid": t["tid"], "upto_ms": first - 3_600_000}).json()
    assert older["last_read_at"] == first                                   # GREATEST: kept
    again = call(client, "/read", {"tid": t["tid"], "upto_ms": 0}).json()
    assert again["last_read_at"] == first
    future = call(client, "/read", {"tid": t["tid"], "upto_ms": ms(datetime.now(timezone.utc)) + 86_400_000}).json()
    assert first <= future["last_read_at"] <= ms(datetime.now(timezone.utc)) + 2_000  # clamped to now, not a day ahead
    stored = pg_owner.execute("SELECT last_read_at <= now() FROM basht_thread_reads").fetchone()[0]
    assert stored is True
    assert pg_owner.execute("SELECT count(*) FROM basht_thread_reads WHERE thread_id = %s", (UUID(hex=t["tid"]),)).fetchone()[0] == 1  # one row, however many reads


def test_the_older_patch_read_counts_too(client, on, pg_owner):
    t = new_thread(client)
    pg_owner.execute("UPDATE basht_threads SET created_at = now() - interval '1 day', last_activity_at = now() - interval '1 minute' WHERE id = %s",
                     (UUID(hex=t["tid"]),))
    assert by_tid(client)[t["tid"]]["unread"] is True
    assert call(client, "/patch", {"tid": t["tid"], "read": True}).status_code == 200  # the B4 mark (basht_threads.last_read_at)
    item = by_tid(client)[t["tid"]]
    assert item["unread"] is False and item["last_read_at"] is not None


def test_other_tabs_and_pinned_carry_the_fields_too(client, on, pg_owner):
    a, b = new_thread(client), new_thread(client)
    call(client, "/patch", {"tid": a["tid"], "pinned": True})
    call(client, "/patch", {"tid": b["tid"], "archived": True, "version": b["version"]})
    assert "unread" in by_tid(client)[a["tid"]] and "unread" in by_tid(client, "archived")[b["tid"]]


# ── scoping: 404 exactly like the other routes ─────────────────────────────────────────────────────────────────────────────────
def test_another_accounts_hidden_and_unknown_threads_are_404_and_write_nothing(client, on, pg_owner):
    primed = pg_owner.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0]
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 'other')", (OTHER, UUID(hex="f" * 32)))
    hidden = new_thread(client)
    pg_owner.execute("UPDATE basht_threads SET hidden_at = now() WHERE id = %s", (UUID(hex=hidden["tid"]),))
    for tid in ("f" * 32, hidden["tid"], "e" * 32):
        r = call(client, "/read", {"tid": tid})
        assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found"}, tid
    assert pg_owner.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == primed  # only the backfill's row
    # a second account cannot use it at all (the conversations live in the owner's own engine agent)
    t = new_thread(client)
    assert call(client, "/read", {"tid": t["tid"]}, OTHER).status_code == 404
    assert pg_owner.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == primed


@pytest.mark.parametrize("body", [{}, {"tid": ""}, {"tid": "A" * 32}, {"tid": "legacy", "upto_ms": -1}, {"tid": "legacy", "upto_ms": "x"},
                                  {"tid": "legacy", "upto_ms": 10**14}, {"tid": "g" * 32}])
def test_bad_bodies_are_refused(client, on, body):
    assert call(client, "/read", body).status_code in (400, 422)


def test_it_needs_an_acting_account(client, on):
    assert call(client, "/read", {"tid": "legacy"}, account=None).status_code == 403


def test_audit_carries_no_tid_and_no_time(client, on, pg_owner):
    t = new_thread(client)
    audit_log.clear()
    call(client, "/read", {"tid": t["tid"], "upto_ms": 1_700_000_000_000})
    dump = json.dumps(audit_log.recent(50), ensure_ascii=False)
    assert "basht.thread.read" in dump and t["tid"] not in dump and str(UUID(hex=t["tid"])) not in dump and "1700000000000" not in dump


def test_a_database_failure_is_a_clean_503(client, on, monkeypatch):
    t = new_thread(client)
    monkeypatch.setenv("APP_DATABASE_URL", "postgresql://nobody@127.0.0.1:1/x")
    r = call(client, "/read", {"tid": t["tid"]})
    assert r.status_code == 503 and r.json()["detail"] == {"code": "unavailable"}


# ── the capability ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def status(client) -> dict:
    return call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()


def test_capabilities_show_read_state_only_with_its_flag(client, threads_env, monkeypatch):
    assert status(client)["capabilities"] == {"search_v2": False, "sync_v1": False, "read_state": False, "history_around": False}
    monkeypatch.setenv("BASHT_READ_STATE", "on")
    assert status(client)["capabilities"]["read_state"] is True
    monkeypatch.setenv("BASHT_THREADS", "off")
    assert "capabilities" not in status(client)  # flag off: exactly the old shape


def test_sync_and_search_capabilities_need_their_flag_and_the_engine(client, threads_env, monkeypatch):
    from app import basht_chat as bc
    monkeypatch.setenv("BASHT_SYNC", "on")
    monkeypatch.setenv("BASHT_SEARCH_V2", "on")
    assert status(client)["capabilities"] == {"search_v2": False, "sync_v1": True, "read_state": False, "history_around": False}  # engine lacks search.scope.v2
    threads_env.features = [*ALL_FEATURES, "search.scope.v2"]
    bc.reset_limits()
    assert status(client)["capabilities"] == {"search_v2": True, "sync_v1": True, "read_state": False, "history_around": False}
    monkeypatch.delenv("BASHT_SEARCH_V2")
    assert status(client)["capabilities"]["search_v2"] is False  # the engine has it, the flag is off
    threads_env.features = [f for f in ALL_FEATURES if f != "events.thread.v1"]
    bc.reset_limits()
    assert status(client)["capabilities"]["sync_v1"] is False  # the flag is on, the engine's events do not name conversations


# ── the one-time backfill when the flag is switched on ────────────────────────────────────────────────────────────────────────
def test_switching_the_flag_on_does_not_show_every_old_conversation_as_unread(client, monkeypatch, pg_owner):
    old = [new_thread(client) for _ in range(3)]
    for t in old:
        pg_owner.execute("UPDATE basht_threads SET created_at = now() - interval '2 days', last_activity_at = now() - interval '1 day' WHERE id = %s",
                         (UUID(hex=t["tid"]),))
    assert "unread" not in by_tid(client)[old[0]["tid"]]                                   # flag off: nothing changes, nothing is read or written
    assert pg_owner.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == 0
    monkeypatch.setenv("BASHT_READ_STATE", "on")
    items = by_tid(client)                                                                   # the first list with the flag on backfills
    assert all(items[t["tid"]]["unread"] is False and items[t["tid"]]["last_read_at"] is not None for t in old) and items["legacy"]["unread"] is False
    rows = pg_owner.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0]
    assert rows == 4                                                                         # three conversations + the legacy one
    for t in old:                                                                            # marked read exactly up to their last activity
        assert pg_owner.execute("SELECT r.last_read_at = t.last_activity_at FROM basht_thread_reads r JOIN basht_threads t ON t.id = r.thread_id "
                                "WHERE t.id = %s", (UUID(hex=t["tid"]),)).fetchone()[0] is True
    by_tid(client)
    by_tid(client, "archived")
    assert pg_owner.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == rows  # idempotent: nothing more is written


def test_a_conversation_created_later_and_answered_elsewhere_shows_unread_until_opened(client, monkeypatch, pg_owner):
    old = new_thread(client)
    monkeypatch.setenv("BASHT_READ_STATE", "on")
    assert by_tid(client)[old["tid"]]["unread"] is False                                     # backfilled
    new = new_thread(client)                                                                 # created after the backfill
    assert by_tid(client)[new["tid"]]["unread"] is False                                     # empty
    pg_owner.execute("UPDATE basht_threads SET created_at = now() - interval '1 hour', last_activity_at = now() - interval '1 minute' WHERE id = %s",
                     (UUID(hex=new["tid"]),))                                                # answered on another device
    pg_owner.execute("UPDATE basht_threads SET last_activity_at = now() WHERE id = %s", (UUID(hex=old["tid"]),))
    items = by_tid(client)
    assert items[new["tid"]]["unread"] is True and items[old["tid"]]["unread"] is True       # a new reply after the backfill = unread
    assert call(client, "/read", {"tid": new["tid"]}).json()["unread"] is False             # the owner opens it
    items = by_tid(client)
    assert items[new["tid"]]["unread"] is False and items[old["tid"]]["unread"] is True


def test_a_read_before_the_first_list_does_not_stop_the_backfill(client, monkeypatch, pg_owner):
    a, b = new_thread(client), new_thread(client)
    for t in (a, b):
        pg_owner.execute("UPDATE basht_threads SET created_at = now() - interval '2 days', last_activity_at = now() - interval '1 day' WHERE id = %s",
                         (UUID(hex=t["tid"]),))
    monkeypatch.setenv("BASHT_READ_STATE", "on")
    assert call(client, "/read", {"tid": a["tid"]}).status_code == 200                       # the very first call is a /read
    assert by_tid(client)[b["tid"]]["unread"] is False                                       # b was backfilled too, not left unread


def test_with_the_flag_off_the_route_answers_404_whatever_the_body(client):
    for body in ({}, {"tid": ""}, {"tid": "A" * 32}, {"tid": "legacy", "upto_ms": -1}, {"tid": "legacy", "upto_ms": "x"}, {"tid": "g" * 32}, []):
        r = call(client, "/read", body)
        assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found"}, body


# ── B6-4 (chain verification): a reply the live feed carries is activity ─────────────────────────────────────────────────────────
# Found by running web -> API -> engine bridge together: `last_activity_at` only moved when the owner SENT, when a page READ the finished
# run, or when the engine's state was asked for. A reply that landed with no page polling that run (the phone was locked) therefore
# never showed as unread. The feed's chat.final / chat.error of an owned, visible conversation now moves `last_activity_at` forward to the
# event's own time (GREATEST, never into the future), only with read state on.
FEED = "/internal/v1/basht/events"


def feed(client, engine, events):
    engine.on("GET", r"/events\?after=0", lambda c: (200, {"ok": True, "epoch": "abcdef", "latest": len(events), "events": events}))
    return call(client, FEED, {})


def aged(pg_owner, tid: str, activity: str = "1 hour") -> None:
    pg_owner.execute("UPDATE basht_threads SET created_at = now() - interval '1 day', last_activity_at = now() - %s::interval WHERE id = %s", (activity, UUID(hex=tid)))


def activity_ms(pg_owner, tid: str) -> int:
    return int(pg_owner.execute("SELECT extract(epoch from last_activity_at) * 1000 FROM basht_threads WHERE id = %s", (UUID(hex=tid),)).fetchone()[0])


def test_a_reply_in_the_feed_makes_the_conversation_unread_without_anyone_polling_the_run(client, on, pg_owner, threads_env):
    t = new_thread(client)
    aged(pg_owner, t["tid"], "1 hour")
    now = ms(datetime.now(timezone.utc))
    assert call(client, "/read", {"tid": t["tid"], "upto_ms": now - 1_800_000}).json()["unread"] is False   # read 30 minutes ago, after the last activity
    assert by_tid(client)[t["tid"]]["unread"] is False
    got = feed(client, threads_env, [{"id": 1, "type": "chat.final", "at": now - 600_000, "thread": t["tid"]}]).json()
    assert got["events"][0]["thread"] == t["tid"]
    assert abs(activity_ms(pg_owner, t["tid"]) - (now - 600_000)) < 5      # the event's own time, not "now"
    assert by_tid(client)[t["tid"]]["unread"] is True
    assert call(client, "/read", {"tid": t["tid"]}).json()["unread"] is False  # and opening it clears it


def test_the_feed_never_moves_activity_back_nor_into_the_future_and_a_replay_changes_nothing(client, on, pg_owner, threads_env):
    old, fut = new_thread(client), new_thread(client)
    aged(pg_owner, old["tid"], "10 minutes"); aged(pg_owner, fut["tid"], "10 minutes")
    before = activity_ms(pg_owner, old["tid"])
    now = ms(datetime.now(timezone.utc))
    feed(client, threads_env, [{"id": 1, "type": "chat.final", "at": now - 7_200_000, "thread": old["tid"]},       # an old event of the ring, replayed
                               {"id": 2, "type": "chat.error", "at": now + 86_400_000, "thread": fut["tid"]}])    # a clock far ahead
    assert activity_ms(pg_owner, old["tid"]) == before
    assert before < activity_ms(pg_owner, fut["tid"]) <= ms(datetime.now(timezone.utc)) + 1_000


def test_only_the_owners_own_visible_conversations_and_only_chat_completions_count(client, on, pg_owner, threads_env):
    mine = new_thread(client)
    aged(pg_owner, mine["tid"], "1 hour")
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title, last_activity_at) VALUES (%s, %s, 'x', now() - interval '1 hour')", (OTHER, UUID(hex="d" * 32)))
    before_other = activity_ms(pg_owner, "d" * 32)
    before_mine = activity_ms(pg_owner, mine["tid"])
    now = ms(datetime.now(timezone.utc))
    feed(client, threads_env, [{"id": 1, "type": "chat.final", "at": now, "thread": "d" * 32},                    # another account's conversation
                               {"id": 2, "type": "chat.final", "at": now, "thread": "Not-A-Tid"},
                               {"id": 3, "type": "approval.resolved", "at": now, "thread": mine["tid"], "approvalId": "approval-123456", "kind": "exec", "decision": "deny"},
                               {"id": 4, "type": "gateway.up", "at": now}])
    assert activity_ms(pg_owner, "d" * 32) == before_other
    assert activity_ms(pg_owner, mine["tid"]) == before_mine              # an approval is not a reply


def test_with_read_state_off_the_feed_writes_nothing(client, pg_owner, threads_env):
    t = new_thread(client)
    aged(pg_owner, t["tid"], "1 hour")
    before = activity_ms(pg_owner, t["tid"])
    feed(client, threads_env, [{"id": 1, "type": "chat.final", "at": ms(datetime.now(timezone.utc)), "thread": t["tid"]}])
    assert activity_ms(pg_owner, t["tid"]) == before
