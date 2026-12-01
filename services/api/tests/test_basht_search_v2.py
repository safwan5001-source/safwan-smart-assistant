"""B6-1: POST /internal/v1/basht/threads/search extended (sources, from_ms/to_ms/limit, Arabic variants, merge and rank, the budget), end
to end against a FAKE engine bridge and real PostgreSQL. Without BASHT_SEARCH_V2 on AND the engine's search.scope.v2 the route is the B4 one."""
from __future__ import annotations

import json
import logging
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from urllib.error import URLError

from app import basht_chat as bc
from app import basht_threads as bt
from app.audit import audit_log
from app.main import app
from tests.basht_threads_support import ALL_FEATURES, OTHER, OWNER, call, new_thread, threads_env  # noqa: F401 - fixture

V2 = [*ALL_FEATURES, "search.scope.v2"]
SEARCH = r"/threads/search"


@pytest.fixture
def client(threads_env):
    return TestClient(app)


@pytest.fixture
def engine(threads_env):
    return threads_env


@pytest.fixture
def v2(engine, monkeypatch):
    monkeypatch.setenv("BASHT_SEARCH_V2", "on")
    engine.features = list(V2)
    bc.reset_limits()
    return engine


def hit(mid: str, at: int, snippet: str = "نص", role: str = "user", **extra) -> dict:
    return {"messageId": mid, "role": role, "at": at, "snippet": snippet, **extra}


def search_calls(engine) -> list[dict]:
    return [c for c in engine.calls if c["path"] == "/threads/search"]


def reply(engine, handler) -> None:
    engine.on("POST", SEARCH, lambda c: (200, {"ok": True, **handler(c)}))


def post(client, body: dict, account: UUID | None = OWNER):
    return call(client, "/search", body, account)


# ── without v2: the B4 route, exactly ───────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("why", ["flag_off", "engine_old"])
def test_without_v2_it_is_the_old_route(client, engine, monkeypatch, why):
    if why == "engine_old":
        monkeypatch.setenv("BASHT_SEARCH_V2", "on")  # the engine does not advertise search.scope.v2
    t = new_thread(client)
    reply(engine, lambda c: {"truncated": False, "results": [{"tid": t["tid"], **hit("msg001", 50)}]})
    r = post(client, {"q": "الفاتورة", "sources": ["app", "main", "whatsapp_owner"]})
    assert r.status_code == 200 and r.json() == {"results": [{"tid": t["tid"], "message_id": "msg001", "role": "user", "at": 50, "snippet": "نص"}],
                                                  "truncated": False}
    calls = search_calls(engine)
    assert len(calls) == 1 and set(calls[0]["body"]) == {"q", "tids"} and calls[0]["body"]["q"] == "الفاتورة"  # one call, no include, no variants
    assert call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()["capabilities"]["search_v2"] is False


def test_without_v2_non_app_sources_are_dropped_and_filters_still_apply(client, engine):
    t = new_thread(client)
    reply(engine, lambda c: {"results": [{"tid": t["tid"], **hit("msg001", 10)}, {"tid": t["tid"], **hit("msg002", 20)}, {"tid": t["tid"], **hit("msg003", 30)}]})
    assert post(client, {"q": "x", "sources": ["main", "whatsapp_owner"]}).json() == {"results": [], "truncated": False}
    assert len(search_calls(engine)) == 0
    r = post(client, {"q": "x", "from_ms": 15, "to_ms": 25}).json()
    assert [x["message_id"] for x in r["results"]] == ["msg002"]
    assert [x["message_id"] for x in post(client, {"q": "x", "limit": 1}).json()["results"]] == ["msg001"]


# ── v2: scope ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_capability_needs_the_flag_and_the_engine(client, v2):
    assert call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()["capabilities"]["search_v2"] is True


def test_default_sources_are_all_three_and_the_engine_builds_the_owner_side_keys(client, v2):
    t = new_thread(client)
    reply(v2, lambda c: {"results": []})
    assert post(client, {"q": "بنك"}).json() == {"results": [], "truncated": False, "indexing": False}
    body = search_calls(v2)[0]["body"]
    assert body["include"] == ["whatsapp_owner", "main"] and set(body["tids"]) == {"legacy", t["tid"]} and body["q"] == "بنك"
    for c in search_calls(v2):  # nothing from the caller can name an engine key: only the fixed source names and the owner's own tids
        assert "agent:" not in json.dumps(c["body"])


@pytest.mark.parametrize("sources,tids_sent,include", [
    (["app"], True, None), (["main"], False, ["main"]), (["whatsapp_owner"], False, ["whatsapp_owner"]),
    (["main", "app"], True, ["main"]), (["whatsapp_owner", "main", "app"], True, ["whatsapp_owner", "main"]), (["main", "main"], False, ["main"]),
])
def test_sources_select_what_is_asked(client, v2, sources, tids_sent, include):
    new_thread(client)
    reply(v2, lambda c: {"results": []})
    assert post(client, {"q": "بنك", "sources": sources}).status_code == 200
    body = search_calls(v2)[0]["body"]
    assert bool(body["tids"]) is tids_sent and body.get("include") == include


def test_a_forbidden_source_is_refused_before_anything_else(client, v2):
    for bad in (["group"], ["whatsapp"], ["whatsapp_group"], ["agent:main:whatsapp:group:1@g.us"], ["*"], [""], "main", ["app", "x"]):
        assert post(client, {"q": "x", "sources": bad}).status_code == 422, bad
    assert search_calls(v2) == []


def test_results_outside_the_requested_scope_are_dropped_silently(client, v2):
    t = new_thread(client)
    stranger = "f" * 32
    reply(v2, lambda c: {"results": [
        {"source": "app", "tid": t["tid"], **hit("msg001", 9)},
        {"source": "app", "tid": stranger, **hit("msg002", 9)},                    # a conversation we never named
        {"source": "app", "tid": None, **hit("msg003", 9)},
        {"source": "main", "tid": None, **hit("msg004", 9)},                         # asked for
        {"source": "whatsapp_owner", "tid": None, **hit("msg005", 9)},               # NOT asked for
        {"source": "whatsapp_group", "tid": None, **hit("msg006", 9)},               # never a thing
        {"source": "other_agent", "tid": None, **hit("msg007", 9)},
        {"source": ["app"], "tid": t["tid"], **hit("msg008", 9)},
        {"tid": t["tid"], **hit("msg009", 9)},                                       # no source = app (an engine answer of the old shape)
        {"source": "app", "tid": t["tid"], **hit("bad id", 9)}, {"source": "app", "tid": t["tid"], **hit("msg010", 9, role="system")}, "x", None]})
    r = post(client, {"q": "x", "sources": ["app", "main"]}).json()
    assert sorted((x["source"], x["message_id"]) for x in r["results"]) == [("app", "msg001"), ("app", "msg009"), ("main", "msg004")]
    assert all(x["tid"] is None for x in r["results"] if x["source"] == "main")


def test_an_owner_side_result_never_carries_a_tid(client, v2):
    reply(v2, lambda c: {"results": [{"source": "main", "tid": "a" * 32, **hit("msg001", 5)}, {"source": "whatsapp_owner", "tid": "legacy", **hit("msg002", 4)}]})
    r = post(client, {"q": "x", "sources": ["main", "whatsapp_owner"]}).json()
    assert [(x["source"], x["tid"]) for x in r["results"]] == [("main", None), ("whatsapp_owner", None)]


def test_hidden_and_other_accounts_conversations_are_never_sent(client, v2, pg_owner):
    mine, hidden = new_thread(client), new_thread(client)
    pg_owner.execute("UPDATE basht_threads SET hidden_at = now() WHERE id = %s", (UUID(hex=hidden["tid"]),))
    pg_owner.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 'other')", (OTHER, UUID(hex="e" * 32)))
    reply(v2, lambda c: {"results": []})
    post(client, {"q": "x"})
    sent = search_calls(v2)[0]["body"]["tids"]
    assert set(sent) == {"legacy", mine["tid"]}


def test_another_account_is_404_and_the_engine_is_not_asked(client, v2):
    new_thread(client)
    for sources in (None, ["main"], ["whatsapp_owner"], ["app"]):
        r = post(client, {"q": "x", **({"sources": sources} if sources else {})}, OTHER)
        assert r.status_code == 404, sources
    assert search_calls(v2) == []


def test_the_legacy_conversation_is_searched(client, v2):
    reply(v2, lambda c: {"results": [{"source": "app", "tid": "legacy", **hit("msg001", 7)}]})
    assert [(x["source"], x["tid"]) for x in post(client, {"q": "x"}).json()["results"]] == [("app", "legacy")]


# ── v2: Arabic variants, merge, rank ────────────────────────────────────────────────────────────────────────────────────────────
def test_variants_are_sent_one_after_the_other_and_at_most_four(client, v2):
    new_thread(client)
    seen: list[str] = []
    reply(v2, lambda c: seen.append(c["body"]["q"]) or {"results": []})
    post(client, {"q": "فاتورة"})
    assert seen == ["فاتورة", "الفاتورة", "وفاتورة", "والفاتورة"]
    seen.clear()
    post(client, {"q": "ab"})
    assert seen == ["ab"]  # nothing to expand
    seen.clear()
    post(client, {"q": "أحمد"})
    assert seen == ["أحمد", "الأحمد", "وأحمد", "احمد"]  # prefixes keep the hamza; the hamza-less spelling is the last slot


def test_the_calls_never_overlap(client, v2):
    import threading
    new_thread(client)
    active = [0]
    peak = [0]
    lock = threading.Lock()

    def handler(c):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        try:
            return {"results": []}
        finally:
            with lock:
                active[0] -= 1
    reply(v2, handler)
    post(client, {"q": "فاتورة"})
    assert peak[0] == 1 and len(search_calls(v2)) == 4


def test_merge_dedupes_on_source_tid_message_and_ranks_the_typed_query_first_then_newest(client, v2):
    t = new_thread(client)
    tid = t["tid"]
    by_q = {
        "فاتورة": [{"tid": tid, **hit("msg001", 1000)}, {"tid": tid, **hit("msg002", 5000)}],
        "الفاتورة": [{"tid": tid, **hit("msg003", 9000)}, {"tid": tid, **hit("msg001", 1000)}],              # msg001 again: one result
        "وفاتورة": [{"tid": tid, **hit("msg002", 5000)}, {"tid": tid, **hit("msg004", 7000)}],
    }
    reply(v2, lambda c: {"results": [{"source": "app", **x} for x in by_q.get(c["body"]["q"], [])]})
    r = post(client, {"q": "فاتورة", "sources": ["app"]}).json()
    assert [x["message_id"] for x in r["results"]] == ["msg002", "msg001", "msg003", "msg004"]  # typed-query matches (newest first), then the rest (newest first)
    assert len({(x["source"], x["tid"], x["message_id"]) for x in r["results"]}) == 4


def test_the_same_message_id_in_two_sources_is_two_results(client, v2):
    reply(v2, lambda c: {"results": [{"source": "main", **hit("msg001", 5)}, {"source": "whatsapp_owner", **hit("msg001", 4)},
                                     {"source": "app", "tid": "legacy", **hit("msg001", 3)}]})
    r = post(client, {"q": "x"}).json()
    assert [x["source"] for x in r["results"]] == ["main", "whatsapp_owner", "app"]


def test_ranking_is_deterministic_for_equal_times(client, v2):
    new_thread(client)
    reply(v2, lambda c: {"results": [{"source": "main", **hit("msg00b", 5)}, {"source": "app", "tid": "legacy", **hit("msg00a", 5)},
                                     {"source": "whatsapp_owner", **hit("msg00c", 5)}]})
    a = post(client, {"q": "x"}).json()["results"]
    assert [x["source"] for x in a] == ["app", "whatsapp_owner", "main"] and a == post(client, {"q": "x"}).json()["results"]


def test_date_filters_apply_to_at_inclusively_in_the_api(client, v2):
    reply(v2, lambda c: {"results": [{"source": "main", **hit(f"msg00{i}", at)} for i, at in enumerate((100, 200, 300, 400), 1)]})
    ids = lambda body: [x["message_id"] for x in post(client, {"q": "x", **body}).json()["results"]]  # noqa: E731
    assert ids({"from_ms": 200, "to_ms": 300}) == ["msg003", "msg002"]
    assert ids({"from_ms": 301}) == ["msg004"] and ids({"to_ms": 99}) == [] and ids({"from_ms": 0}) == ["msg004", "msg003", "msg002", "msg001"]
    assert post(client, {"q": "x", "from_ms": 5, "to_ms": 4}).status_code == 400
    assert post(client, {"q": "x", "from_ms": -1}).status_code == 422
    assert not any(d for d in search_calls(v2) if "from_ms" in json.dumps(d["body"]))  # the engine is never given the dates


def test_the_limit_caps_the_answer_and_marks_it_truncated(client, v2):
    reply(v2, lambda c: {"results": [{"source": "main", **hit(f"msg{i:03d}", i)} for i in range(1, 26)]})
    r = post(client, {"q": "x"}).json()
    assert len(r["results"]) == 25 and r["truncated"] is False and r["results"][0]["at"] == 25
    r = post(client, {"q": "x", "limit": 5}).json()
    assert [x["at"] for x in r["results"]] == [25, 24, 23, 22, 21] and r["truncated"] is True
    assert post(client, {"q": "x", "limit": 26}).status_code == 422 and post(client, {"q": "x", "limit": 0}).status_code == 422


def test_merged_results_over_the_limit_are_cut_to_25(client, v2):
    t = new_thread(client)
    n = {"i": 0}

    def handler(c):
        n["i"] += 1
        return {"results": [{"source": "app", "tid": t["tid"], **hit(f"m{n['i']}x{i:03d}", n["i"] * 1000 + i)} for i in range(25)]}
    reply(v2, handler)
    r = post(client, {"q": "فاتورة", "sources": ["app"]}).json()
    assert len(r["results"]) == 25 and r["truncated"] is True
    assert [x["message_id"][:2] for x in r["results"]] == ["m1"] * 25  # the typed query's 25 first


def test_indexing_and_truncated_come_from_the_engine(client, v2):
    reply(v2, lambda c: {"results": [], "truncated": True, "indexing": True})
    assert post(client, {"q": "x"}).json() == {"results": [], "truncated": True, "indexing": True}


# ── v2: the budget and failures ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_budget_stops_the_variants_and_marks_the_answer_truncated(client, v2, monkeypatch):
    new_thread(client)
    now = [100.0]
    monkeypatch.setattr(bt, "_clock", lambda: now[0])
    seen: list[str] = []

    def handler(c):
        seen.append(c["body"]["q"])
        now[0] += 1.6  # each engine call "takes" 1.6 s
        return {"results": [{"source": "main", **hit(f"msg{len(seen):03d}", len(seen))}]}
    reply(v2, handler)
    r = post(client, {"q": "فاتورة"}).json()
    assert seen == ["فاتورة", "الفاتورة", "وفاتورة"]  # started at 0.0, 1.6, 3.2 s; the fourth would start at 4.8 s: past the 4 s budget
    assert r["truncated"] is True and len(r["results"]) == 3
    seen.clear()
    now[0] = 0
    monkeypatch.setattr(bt, "SEARCH_BUDGET", 100.0)
    assert post(client, {"q": "فاتورة"}).json()["truncated"] is False and len(seen) == 4


def _spy_engine(monkeypatch, now, advance):
    """Record the timeout of every engine call (the whole-call deadline is not exercised here) and move the fake clock."""
    timeouts: list[float] = []
    real = bt.engine_json

    def spy(method, path, body=None, *, timeout=bt.READ_TIMEOUT, deadline=None):
        timeouts.append(timeout)
        now[0] += advance(len(timeouts))
        return real(method, path, body, timeout=timeout)
    monkeypatch.setattr(bt, "engine_json", spy)
    return timeouts


def test_a_variant_is_not_started_with_less_than_the_minimum_left(client, v2, monkeypatch):
    new_thread(client)
    now = [0.0]
    monkeypatch.setattr(bt, "_clock", lambda: now[0])
    timeouts = _spy_engine(monkeypatch, now, lambda n: 3.7)  # the typed query "takes" 3.7 s: 0.3 s left, below SEARCH_MIN_CALL
    reply(v2, lambda c: {"results": []})
    assert post(client, {"q": "فاتورة"}).json()["truncated"] is True
    assert timeouts == [bt.SEARCH_BUDGET]  # the typed query itself waits at most the budget (not the old 30 s)


def test_every_call_waits_at_most_what_is_left_of_the_budget(client, v2, monkeypatch):
    new_thread(client)
    now = [0.0]
    monkeypatch.setattr(bt, "_clock", lambda: now[0])
    timeouts = _spy_engine(monkeypatch, now, lambda n: 1.0 if n == 1 else 0.0)
    reply(v2, lambda c: {"results": []})
    assert post(client, {"q": "فاتورة"}).json()["truncated"] is False
    assert len(timeouts) == 4 and timeouts[0] == bt.SEARCH_BUDGET == 4.0 and all(abs(t - 3.0) < 1e-9 for t in timeouts[1:])  # 4 s budget - 1 s used


def test_no_single_call_waits_longer_than_the_cap(client, v2, monkeypatch):
    new_thread(client)
    now = [0.0]
    monkeypatch.setattr(bt, "_clock", lambda: now[0])
    monkeypatch.setattr(bt, "SEARCH_BUDGET", 60.0)
    timeouts = _spy_engine(monkeypatch, now, lambda n: 0.0)
    reply(v2, lambda c: {"results": []})
    post(client, {"q": "فاتورة"})
    assert timeouts == [bt.SEARCH_CALL_CAP] * 4 and bt.SEARCH_CALL_CAP == 8.0


def test_the_whole_search_is_bounded_by_the_budget_not_by_the_engines_patience(client, v2, monkeypatch):
    """A real clock: an engine that never answers costs the typed query at most the budget (a 502), never 30 s."""
    import time
    new_thread(client)
    monkeypatch.setattr(bt, "SEARCH_BUDGET", 0.6)
    v2.on("POST", SEARCH, lambda c: (time.sleep(2.5), (200, {"ok": True, "results": []}))[1])
    start = time.monotonic()
    r = post(client, {"q": "فاتورة"})
    assert r.status_code == 502 and r.json()["detail"] == {"code": "basht_unavailable"} and time.monotonic() - start < 2.0


def test_the_typed_query_failing_is_a_clean_502_and_nothing_else_is_tried(client, v2):
    new_thread(client)
    for answer in (URLError("reset"), (500, {"ok": False, "error": "boom /data/x"}), (200, b"not json"), (200, [1, 2]), (404, {"ok": False})):
        v2.calls.clear()
        v2.on("POST", SEARCH, (lambda a: lambda c: a)(answer))
        r = post(client, {"q": "فاتورة"})
        assert r.status_code in (502, 404) and set(r.json()["detail"]) == {"code"}, answer
        assert r.json()["detail"]["code"] in ("basht_unavailable", "not_found") and "/data" not in r.text and "boom" not in r.text
        assert len(search_calls(v2)) == 1  # the other variants are not tried against an engine that just failed


def test_a_later_variant_failing_keeps_what_was_found_and_says_truncated(client, v2):
    t = new_thread(client)
    state = {"n": 0}

    def handler(c):
        state["n"] += 1
        if state["n"] == 1:
            return 200, {"ok": True, "results": [{"source": "app", "tid": t["tid"], **hit("msg001", 5)}]}
        return URLError("timed out") if state["n"] == 2 else (429, {"ok": False, "error": "rate_limited"})
    v2.on("POST", SEARCH, handler)
    r = post(client, {"q": "فاتورة", "sources": ["app"]})
    assert r.status_code == 200 and [x["message_id"] for x in r.json()["results"]] == ["msg001"] and r.json()["truncated"] is True
    assert state["n"] == 2  # stopped at the first failure: no more calls into a struggling engine
    state["n"] = 1
    v2.on("POST", SEARCH, lambda c: (429, {"ok": False, "error": "rate_limited"}))
    r = post(client, {"q": "فاتورة"})
    assert r.status_code == 429 and r.json()["detail"] == {"code": "rate_limited"}  # the typed query itself was rate-limited: say so


def test_a_legacy_search_cut_to_the_limit_says_truncated(client, engine):
    t = new_thread(client)
    reply(engine, lambda c: {"results": [{"tid": t["tid"], **hit(f"msg{i:03d}", i)} for i in range(1, 6)]})
    r = post(client, {"q": "x", "limit": 3}).json()
    assert len(r["results"]) == 3 and r["truncated"] is True
    assert post(client, {"q": "x", "limit": 5}).json()["truncated"] is False


def test_the_engine_rate_limiting_a_later_variant_is_a_partial_answer(client, v2):
    t = new_thread(client)
    state = {"n": 0}

    def handler(c):
        state["n"] += 1
        if state["n"] == 1:
            return 200, {"ok": True, "results": [{"source": "app", "tid": t["tid"], **hit("msg001", 5)}]}
        return 429, {"ok": False, "error": "rate_limited"}
    v2.on("POST", SEARCH, handler)
    r = post(client, {"q": "فاتورة", "sources": ["app"]})
    assert r.status_code == 200 and r.json()["truncated"] is True and len(r.json()["results"]) == 1 and state["n"] == 2


# ── v2: snippets, audit, logs ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_snippets_are_redacted_again_and_capped(client, v2):
    reply(v2, lambda c: {"results": [
        {"source": "main", **hit("msg001", 9, "المفتاح sk-ant-api03-abcdefghijklmnop1234 في /data/workspace/x.md")},
        {"source": "main", **hit("msg002", 8, "ك" * 900)},
        {"source": "main", **hit("msg003", 7, "/data/only/a/path")},       # nothing left to show: dropped
        {"source": "main", **hit("msg004", 6, 5)}, {"source": "main", **hit("msg005", 5, None)},
        {"source": "main", **hit("msg006", 4, "Bearer abcdefghijklmnopqrstu12345 token")}]})
    r = post(client, {"q": "x", "sources": ["main"]}).json()["results"]
    by = {x["message_id"]: x["snippet"] for x in r}
    assert by["msg001"] == "المفتاح ••• في …" and len(by["msg002"]) == 300 and "msg003" not in by and "msg004" not in by and "msg005" not in by
    assert "abcdefghijklmnopqrstu12345" not in by["msg006"]
    assert "/data" not in json.dumps(r) and "sk-ant" not in json.dumps(r)


def test_neither_the_audit_nor_the_logs_carry_the_query_a_snippet_or_a_tid(client, v2, caplog):
    t = new_thread(client)
    reply(v2, lambda c: {"results": [{"source": "app", "tid": t["tid"], **hit("msgSECRET1", 9, "سر الكلمة العجيبة")}]})
    audit_log.clear()
    with caplog.at_level(logging.DEBUG):
        r = post(client, {"q": "الكلمة السرية"})
    assert r.status_code == 200
    dump = json.dumps(audit_log.recent(100), ensure_ascii=False) + caplog.text
    for secret in ("الكلمة السرية", "الكلمة", "العجيبة", t["tid"], str(UUID(hex=t["tid"])), "msgSECRET1"):
        assert secret not in dump, secret
    assert "basht.thread.search" in dump and '"variants"' in dump


def test_the_query_is_cleaned_like_before(client, v2):
    reply(v2, lambda c: {"results": []})
    assert post(client, {"q": "  \x00\x07 \n"}).status_code == 400
    post(client, {"q": " ab\x00c "})
    assert search_calls(v2)[0]["body"]["q"] == "ab c"
