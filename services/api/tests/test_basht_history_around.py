"""B6 (E2): POST /internal/v1/basht/threads/history with `around` (a window centred on one message: a search hit opens at its message).
End to end against a FAKE engine bridge and real PostgreSQL. The engine is asked with `around` ONLY when it advertises history.around.v1;
without it the answer is 409 not_supported (the app keeps paging back with `before`)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import basht_chat as bc
from app.main import app
from tests.basht_threads_support import ALL_FEATURES, OTHER, OWNER, call, new_thread, threads_env  # noqa: F401 - fixture

AROUND = [*ALL_FEATURES, "history.around.v1"]
HIST = r"/threads/(?P<tid>[^/]+)/history\?.*"


@pytest.fixture
def client(threads_env):
    return TestClient(app)


@pytest.fixture
def engine(threads_env):
    return threads_env


@pytest.fixture
def around(engine):
    engine.features = list(AROUND)
    bc.reset_limits()
    return engine


def row(i: int) -> dict:
    return {"role": "assistant" if i % 2 else "user", "text": f"m{i}", "at": 1_800_000_000_000 + i, "id": f"r{i:05d}", "media": []}


def window(c) -> tuple[int, dict]:
    """A fake engine answering ?around=<id>&limit=<n>: n rows centred on the id out of a 600-row thread."""
    q = c["path"].split("?", 1)[1]
    params = dict(p.split("=", 1) for p in q.split("&"))
    at = int(params["around"][1:])
    n = int(params["limit"])
    lo = max(0, at - n // 2)
    hi = min(600, lo + n)
    return 200, {"ok": True, "thread": c["m"]["tid"], "messages": [row(i) for i in range(lo, hi)], "found": True,
                 "earlier": f"r{lo:05d}" if lo > 0 else None, "later": f"r{hi - 1:05d}" if hi < 600 else None}


def history_calls(engine) -> list[dict]:
    return [c for c in engine.calls if "/history" in c["path"]]


def test_the_capability_follows_the_engine(client, engine):
    status = lambda: call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()["capabilities"]  # noqa: E731
    assert status()["history_around"] is False
    engine.features = list(AROUND)
    bc.reset_limits()
    assert status()["history_around"] is True


def test_one_request_opens_the_window_at_the_hit(client, around):
    t = new_thread(client)
    around.on("GET", HIST, window)
    r = call(client, "/history", {"tid": t["tid"], "around": "r00003", "limit": 21})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["tid"] == t["tid"] and j["found"] is True and j["earlier"] is None and j["later"] == "r00020"
    assert [m["id"] for m in j["messages"]][:4] == ["r00000", "r00001", "r00002", "r00003"] and len(j["messages"]) == 21
    assert [c["path"].split("/history")[1] for c in history_calls(around)] == ["?around=r00003&limit=21"]


def test_without_the_feature_it_is_409_not_supported_and_the_engine_is_not_asked(client, engine):
    t = new_thread(client)
    engine.on("GET", HIST, lambda c: (200, {"ok": True, "messages": [], "earlier": None}))
    r = call(client, "/history", {"tid": t["tid"], "around": "r00003"})
    assert r.status_code == 409 and r.json()["detail"] == {"code": "not_supported"}
    assert history_calls(engine) == []
    # the old shapes are untouched: no `later` without around
    ok = call(client, "/history", {"tid": t["tid"], "limit": 5, "before": "r00040"})
    assert ok.status_code == 200 and "later" not in ok.json()


def test_an_unreadable_status_is_503_like_every_engine_read(client, around):
    from tests.basht_threads_support import no_answer
    t = new_thread(client)
    around.on("GET", r"/status", no_answer)
    bc.reset_limits()
    assert call(client, "/history", {"tid": t["tid"], "around": "r00003"}).status_code == 503


@pytest.mark.parametrize("bad", ["abc", "has space1234", "r00003.r00004", "x" * 101, "<script>", "../../etc", "r000;03", ""])
def test_a_bad_id_is_400_bad_cursor_and_never_reaches_the_engine(client, around, bad):
    t = new_thread(client)
    around.on("GET", HIST, window)
    r = call(client, "/history", {"tid": t["tid"], "around": bad})
    assert r.status_code == 400 and r.json()["detail"] == {"code": "bad_request", "reason": "bad_cursor"}
    assert history_calls(around) == []


def test_around_with_before_is_400(client, around):
    t = new_thread(client)
    around.on("GET", HIST, window)
    r = call(client, "/history", {"tid": t["tid"], "around": "r00003", "before": "r00009"})
    assert r.status_code == 400 and r.json()["detail"] == {"code": "bad_request", "reason": "around_and_before"}
    assert history_calls(around) == []


def test_another_accounts_tid_is_404_whatever_the_body(client, around):
    mine = new_thread(client)
    around.on("GET", HIST, window)
    for body in ({"around": "r00003"}, {"around": "bad"}, {"around": "r00003", "before": "r00009"}):
        r = call(client, "/history", {"tid": mine["tid"], **body}, account=OTHER)
        assert r.status_code == 404, (body, r.text)
    assert history_calls(around) == []
    assert call(client, "/history", {"tid": mine["tid"], "around": "r00003"}).status_code == 200  # the owner's own


def test_a_missing_row_is_found_false_with_no_cursors(client, around):
    t = new_thread(client)
    around.on("GET", HIST, lambda c: (200, {"ok": True, "thread": c["m"]["tid"], "messages": [], "earlier": None, "later": None, "found": False}))
    j = call(client, "/history", {"tid": t["tid"], "around": "gone-0001"}).json()
    assert j == {"tid": t["tid"], "messages": [], "earlier": None, "later": None, "found": False}


def test_the_engines_bad_cursor_is_400_and_other_failures_are_fixed_codes(client, around):
    t = new_thread(client)
    around.on("GET", HIST, lambda c: (400, {"ok": False, "error": "bad_request", "reason": "bad_cursor"}))
    assert call(client, "/history", {"tid": t["tid"], "around": "r00003"}).json()["detail"] == {"code": "bad_request", "reason": "bad_cursor"}
    around.on("GET", HIST, lambda c: (503, {"ok": False, "error": "link_down"}))
    r = call(client, "/history", {"tid": t["tid"], "around": "r00003"})
    assert r.status_code == 409 and r.json()["detail"] == {"code": "link_down"}
    around.on("GET", HIST, lambda c: (500, {"ok": False, "error": "boom /data/secret"}))
    r = call(client, "/history", {"tid": t["tid"], "around": "r00003"})
    assert r.status_code == 502 and "secret" not in r.text


def test_cursors_from_the_engine_are_sanitised(client, around):
    t = new_thread(client)
    around.on("GET", HIST, lambda c: (200, {"ok": True, "messages": [row(1)], "earlier": "a b", "later": "r00003.r00004", "found": True}))
    j = call(client, "/history", {"tid": t["tid"], "around": "r00001"}).json()
    assert j["earlier"] is None and j["later"] is None  # `later` is a plain message id only; a malformed cursor never passes


def test_up_and_down_walk_covers_the_thread_without_gaps(client, around):
    t = new_thread(client)
    around.on("GET", HIST, window)

    seen = {}
    r = call(client, "/history", {"tid": t["tid"], "around": "r00300", "limit": 21}).json()
    for m in r["messages"]:
        seen[m["id"]] = seen.get(m["id"], 0) + 1
    nxt = r["later"]
    while nxt:
        r = call(client, "/history", {"tid": t["tid"], "around": nxt, "limit": 21}).json()
        for m in r["messages"]:
            seen[m["id"]] = seen.get(m["id"], 0) + 1
        nxt = r["later"]
    assert max(int(i[1:]) for i in seen) == 599
    assert [i for i in range(290, 600) if f"r{i:05d}" not in seen] == []  # no gap going down from the hit


def test_the_legacy_tid_and_the_window_limit(client, around):
    around.on("GET", HIST, window)
    j = call(client, "/history", {"tid": "legacy", "around": "r00100", "limit": 5}).json()
    assert j["tid"] == "legacy" and [m["id"] for m in j["messages"]] == [f"r{i:05d}" for i in range(98, 103)]
    assert call(client, "/history", {"tid": "legacy", "around": "r00100", "limit": 101}).status_code == 422  # the same limit as before
