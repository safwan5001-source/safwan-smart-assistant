"""P2 Track C, item 9: the authoritative usage meter -> budget guard (HQ track 0006).

  * POST /usage/model-events (gateway principals): provider-reported usage, idempotent by (provider, request_id), cost computed
    by the control plane from a versioned price table (simulation prices), never taken from the client;
  * per-agent and global day / month aggregation in the budget time zone (Asia/Riyadh by default, DEC-19), UTC stored;
  * POST /budget/precheck: allow / deny + remaining with a reservation of the estimated cost, settled by the actual event, so
    concurrent calls cannot overshoot; hard deny at 100 % including reservations; 50 / 80 / 100 % alerts audited once.
The 1,000-call simulation and the concurrency tests use the real API / real Postgres; no provider is called.
"""
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg
import pytest

from app.hq import usage as meter
from app.hq.db import hq_transaction
from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, agent_principal, code, new_task, ok, seed, start

AGENTS6 = ("main", "mizan", "mimar", "rawaj", "ibdaa", "miyar")       # five TD-A + one TD-B
SIM = {"provider": "openai", "model": "sim-gpt-s"}                    # simulation price: $1 in / $2 out per MTok
CALL = {"in": 1000, "out": 500}                                       # = 0.001 + 0.001 = 0.002 USD exactly
CALL_COST = Decimal("0.002")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _pre(hq, agent, est_in=CALL["in"], est_out=CALL["out"], **kw):
    return hq.agent(agent, f"{P}/budget/precheck", {"agent_id": agent, **SIM, "est_input_tokens": est_in,
                                                     "est_output_tokens": est_out, **kw}, auto_session=False)


def _event(hq, agent, rid=None, inp=CALL["in"], out=CALL["out"], reservation=None, model=None, ts=None, **kw):
    body = {"agent_id": agent, **SIM, "input_tokens": inp, "output_tokens": out, "request_id": rid or ("req_" + uuid.uuid4().hex),
            "ts": ts or _now(), **kw}
    if model:
        body["model"] = model
    if reservation:
        body["reservation_id"] = reservation
    return hq.agent(agent, f"{P}/usage/model-events", body, auto_session=False)


def _cap(hq, cap, agent=None, period="day"):
    body = {"scope_kind": "agent" if agent else "global", "period": period, "cap_usd": str(cap)}
    if agent:
        body["agent_id"] = agent
    ok(hq.owner(f"{P}/budgets", body))


# ── the 1,000-call simulation ─────────────────────────────────────────────────────────────────────────────────────────
def test_simulation_1000_calls_across_6_agents_hits_every_cap_exactly(hq, owner_sql):
    seed(hq)
    caps = {"main": Decimal("0.30"), "mizan": Decimal("0.20"), "mimar": Decimal("0.10"), "rawaj": Decimal("0.05"),
            "ibdaa": Decimal("0.40"), "miyar": Decimal("0.06")}
    gcap = Decimal("1.000")
    for a, c in caps.items():
        _cap(hq, c, agent=a)
    _cap(hq, gcap)
    _cap(hq, "5", period="month")
    # the independent model of what MUST happen
    spent = {a: Decimal(0) for a in AGENTS6}
    expected_allow = []
    for i in range(1000):
        a = AGENTS6[i % 6]
        fits = spent[a] + CALL_COST <= caps[a] and sum(spent.values()) + CALL_COST <= gcap
        expected_allow.append(fits)
        if fits:
            spent[a] += CALL_COST
    allowed = denied = 0
    for i in range(1000):
        a = AGENTS6[i % 6]
        r = ok(_pre(hq, a))
        assert (r["decision"] == "allow") is expected_allow[i], (i, a, r)
        if r["decision"] == "deny":
            denied += 1
            assert r["reservation_id"] is None and r["reasons"]
            continue
        allowed += 1
        assert r["estimated_cost_usd"] == "0.002" and r["simulation_prices"] is True
        e = ok(_event(hq, a, rid=f"sim-{i}", reservation=r["reservation_id"]))
        assert e["cost_usd"] == "0.002" and e["reservation"] == "settled"
        for b in e["budgets"]:
            assert Decimal(b["spent_usd"]) <= Decimal(b["cap_usd"]), (i, b)        # never above a cap, at any point
    assert (allowed, denied) == (500, 500)
    # exact end state: the global cap is hit to the last 0.002, and rawaj / miyar / mimar / mizan hit their own exactly
    assert spent == {"main": Decimal("0.296"), "mizan": Decimal("0.200"), "mimar": Decimal("0.100"), "rawaj": Decimal("0.050"),
                     "ibdaa": Decimal("0.294"), "miyar": Decimal("0.060")}
    assert sum(spent.values()) == gcap
    db = dict(owner_sql.execute("SELECT agent_id, sum(cost_usd) FROM hq.model_usage_events GROUP BY 1").fetchall())
    assert {a: Decimal(v) for a, v in db.items()} == {a: v for a, v in spent.items() if v}
    assert owner_sql.execute("SELECT sum(cost_usd), count(*) FROM hq.model_usage_events").fetchone() == (gcap, 500)
    assert owner_sql.execute("SELECT state, count(*) FROM hq.budget_reservations GROUP BY 1").fetchall() == [("settled", 500)]
    for a in ("rawaj", "miyar", "mimar", "mizan"):
        assert spent[a] == caps[a]
        d = ok(hq.agent(a, f"{P}/budget/check", {"agent_id": a}))
        assert d["decision"] == "deny" and d["alert_level"] == 100
    # each threshold is audited exactly once per scope
    rows = owner_sql.execute("SELECT detail->>'scope_kind', detail->>'agent', detail->>'threshold' FROM hq.audit_events"
                             " WHERE action = 'budget.threshold' AND detail->>'source' = 'model_event' ORDER BY seq").fetchall()
    agent_rows = sorted((a, int(t)) for s, a, t in rows if s == "agent")
    exp = sorted((a, t) for a in AGENTS6 for t in (50, 80, 100) if spent[a] / caps[a] * 100 >= t)
    assert agent_rows == exp
    assert sorted(int(t) for s, _, t in rows if s == "global") == [50, 80, 100]
    # the summary aggregates the same numbers
    s = ok(hq.owner(f"{P}/usage/summary", {}))
    day = {r["agent_id"]: r for r in s["rows"] if r["period"] == "day"}
    assert s["timezone"] == "Asia/Riyadh" and Decimal(day["*"]["spent_usd"]) == gcap and day["*"]["events"] == 500
    assert all(Decimal(day[a]["spent_usd"]) == spent[a] for a in AGENTS6)


# ── concurrency: reservations, not a race, decide ─────────────────────────────────────────────────────────────────────
def _concurrent_prechecks(hq_db, agents):
    results, barrier = [None] * len(agents), threading.Barrier(len(agents))

    def worker(i, a):
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        try:
            p = agent_principal(a)
            barrier.wait()
            with hq_transaction(conn, p):
                results[i] = meter.precheck(conn, p, agent_id=a, provider=SIM["provider"], model=SIM["model"],
                                            est_input_tokens=CALL["in"], est_output_tokens=CALL["out"])["decision"]
        except Exception as e:  # noqa: BLE001
            results[i] = repr(e)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i, a)) for i, a in enumerate(agents)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    return results


def test_concurrent_prechecks_of_one_agent_reserve_exactly_up_to_the_cap(hq, hq_db, owner_sql):
    seed(hq)
    _cap(hq, Decimal("0.020"), agent="mizan")          # exactly 10 calls
    for rnd in range(3):
        res = _concurrent_prechecks(hq_db, ["mizan"] * 30)
        assert res.count("allow") == (10 if rnd == 0 else 0) and res.count("deny") == 30 - res.count("allow"), res
    assert owner_sql.execute("SELECT sum(est_cost_usd), count(*) FROM hq.budget_reservations WHERE state = 'active'").fetchone() \
        == (Decimal("0.0200000000"), 10)


def test_concurrent_prechecks_across_agents_never_overshoot_the_global_cap(hq, hq_db, owner_sql):
    seed(hq)
    _cap(hq, Decimal("0.050"))                         # exactly 25 calls, for everyone together
    res = _concurrent_prechecks(hq_db, [a for a in AGENTS6 for _ in range(10)])
    assert res.count("allow") == 25 and res.count("deny") == 35, res
    assert owner_sql.execute("SELECT sum(est_cost_usd) FROM hq.budget_reservations").fetchone()[0] == Decimal("0.05")


# ── idempotency, server-side cost, prices ────────────────────────────────────────────────────────────────────────────
def test_events_are_idempotent_by_request_id_and_the_client_never_sends_a_cost(hq, owner_sql):
    seed(hq)
    ts = _now()
    e1 = ok(_event(hq, "mizan", rid="msg_01", ts=ts))
    assert e1["duplicate"] is False and e1["cost_usd"] == "0.002" and e1["key_scope"] == "domain"
    e2 = ok(_event(hq, "mizan", rid="msg_01", ts=ts))
    assert e2["duplicate"] is True and e2["event_id"] == e1["event_id"]
    assert code(_event(hq, "mizan", rid="msg_01", ts=ts, inp=1)) == "usage_event_conflict"          # same id, other usage
    assert code(_event(hq, "mimar", rid="msg_01", ts=ts)) == "usage_event_conflict"                  # same id, another agent
    r = hq.agent("mizan", f"{P}/usage/model-events", {"agent_id": "mizan", **SIM, "request_id": "x1", "ts": ts, "cost_usd": "0"},
                 auto_session=False)
    assert r.status_code == 422                                                                       # no cost field at all
    assert owner_sql.execute("SELECT count(*), sum(cost_usd) FROM hq.model_usage_events").fetchone() == (1, Decimal("0.002"))
    # cache tokens are priced separately; an unknown model is priced by the conservative default row, never free
    e = ok(_event(hq, "mizan", inp=0, out=0, cache_read_tokens=2_000_000, cache_write_tokens=1_000_000))
    assert e["cost_usd"] == "2"                                                                       # 2 x 0.5 + 1 x 1
    e = ok(_event(hq, "mizan", model="never-heard-of-it", inp=1_000_000, out=0))
    assert e["priced_by_default"] is True and e["cost_usd"] == "30"
    assert code(_event(hq, "mizan", ts=(datetime.now(timezone.utc) - timedelta(days=8)).isoformat())) == "usage_ts_out_of_range"


def test_prices_are_versioned_and_owner_only(hq, owner_sql):
    seed(hq)
    e_old = ok(_event(hq, "mizan"))
    body = {"price_version": "sim-2026-12", **SIM, "input_per_mtok": "2", "output_per_mtok": "4", "cache_read_per_mtok": "1",
            "cache_write_per_mtok": "2", "simulation": True}
    assert code(hq.agent("main", f"{P}/usage/prices", body)) == "owner_only"
    ok(hq.owner(f"{P}/usage/prices", body))
    assert code(hq.owner(f"{P}/usage/prices", body)) == "price_version_exists"
    e_new = ok(_event(hq, "mizan"))
    assert (e_old["price_version"], e_old["cost_usd"], e_new["price_version"], e_new["cost_usd"]) == \
        ("sim-2026-11", "0.002", "sim-2026-12", "0.004")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("UPDATE hq.model_prices SET input_per_mtok = 0")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("UPDATE hq.model_usage_events SET cost_usd = 0")                        # append-only
    assert any(p["price_version"] == "sim-2026-12" for p in ok(hq.agent("mizan", f"{P}/usage/prices/list"))["prices"])


# ── reservations: adjust, release, lapse ──────────────────────────────────────────────────────────────────────────────
def test_the_actual_event_replaces_the_estimate(hq):
    seed(hq)
    _cap(hq, Decimal("0.010"), agent="mizan")
    r = ok(_pre(hq, "mizan", est_out=4500))                         # max_tokens 4500 -> estimate 0.001 + 0.009 = 0.010
    assert r["decision"] == "allow" and r["estimated_cost_usd"] == "0.01" and r["budgets"][0]["remaining_usd"] == "0"
    assert ok(_pre(hq, "mizan", est_in=1, est_out=0))["decision"] == "deny"        # 100 % including the reservation
    e = ok(_event(hq, "mizan", reservation=r["reservation_id"]))   # actually 0.002
    assert e["reservation"] == "settled" and e["budgets"][0]["spent_usd"] == "0.002" and e["budgets"][0]["reserved_usd"] == "0"
    assert ok(_pre(hq, "mizan"))["budgets"][0]["remaining_usd"] == "0.006"
    # a second event cannot settle the same reservation again; its usage is still recorded
    e2 = ok(_event(hq, "mizan", reservation=r["reservation_id"]))
    assert e2["reservation"] == "already_settled" and e2["budgets"][0]["spent_usd"] == "0.004"


def test_release_and_lapse(hq, owner_sql):
    seed(hq)
    _cap(hq, Decimal("0.004"), agent="mimar")
    r1 = ok(_pre(hq, "mimar"))
    r2 = ok(_pre(hq, "mimar"))
    assert ok(_pre(hq, "mimar"))["decision"] == "deny"
    ok(hq.agent("mimar", f"{P}/budget/release", {"reservation_id": r1["reservation_id"]}))
    assert code(hq.agent("mimar", f"{P}/budget/release", {"reservation_id": r1["reservation_id"]})) == "reservation_not_active"
    assert code(hq.agent("mizan", f"{P}/budget/release", {"reservation_id": r2["reservation_id"]})) == "reservation_not_active"
    r3 = ok(_pre(hq, "mimar"))
    assert r3["decision"] == "allow"
    # r2's gateway never reports: once it expires it counts as SPENT at its estimate (omission is never free)
    owner_sql.execute("SET session_replication_role = replica")
    owner_sql.execute("UPDATE hq.budget_reservations SET expires_at = created_at + interval '1 microsecond'"
                      " WHERE reservation_id = %s", (r2["reservation_id"],))
    owner_sql.execute("SET session_replication_role = origin")
    d = ok(hq.agent("mimar", f"{P}/budget/check", {"agent_id": "mimar"}))
    assert d["budgets"][0]["spent_usd"] == "0.002"
    s = ok(hq.agent("mimar", f"{P}/usage/summary", {}))
    day = [x for x in s["rows"] if x["period"] == "day"][0]
    assert Decimal(day["lapsed_usd"]) == Decimal("0.002") and Decimal(day["reserved_usd"]) == Decimal("0.002")


# ── periods in the budget time zone ───────────────────────────────────────────────────────────────────────────────────
def test_day_and_month_follow_asia_riyadh_and_are_stored_in_utc(hq, owner_sql):
    seed(hq)
    riyadh = ZoneInfo("Asia/Riyadh")
    local_midnight = datetime.now(riyadh).replace(hour=0, minute=0, second=0, microsecond=0)
    before, after = local_midnight - timedelta(minutes=1), local_midnight + timedelta(seconds=1)
    if after > datetime.now(riyadh):
        pytest.skip("within the first second of the Riyadh day")
    price_id = owner_sql.execute("SELECT price_id FROM hq.model_prices WHERE model = 'sim-gpt-s'").fetchone()[0]
    for rid, at, cost in (("b", before, "1"), ("a", after, "2")):
        owner_sql.execute("INSERT INTO hq.model_usage_events (provider, request_id, agent_id, gateway, key_scope, model, input_tokens,"
                          " output_tokens, cache_read_tokens, cache_write_tokens, provider_ts, received_at, price_id, price_version,"
                          " priced_by_default, cost_usd, body_digest) VALUES ('openai', %s, 'rawaj', 'TD-A', 'domain', 'sim-gpt-s',"
                          " 0, 0, 0, 0, %s, %s, %s, 'sim-2026-11', false, %s, %s)", (rid, at, at, price_id, cost, "0" * 64))
    _cap(hq, "100", agent="rawaj")
    _cap(hq, "100", agent="rawaj", period="month")
    b = {x["period"]: x for x in ok(hq.agent("rawaj", f"{P}/budget/check", {"agent_id": "rawaj"}))["budgets"]}
    assert b["day"]["spent_usd"] == "2"                       # 23:59 Riyadh yesterday is not today, even if it is today in UTC
    assert b["month"]["spent_usd"] == ("2" if local_midnight.day == 1 else "3")
    assert owner_sql.execute("SELECT received_at FROM hq.model_usage_events WHERE request_id = 'a'").fetchone()[0] == after
    s = ok(hq.agent("rawaj", f"{P}/usage/summary", {}))
    day = [x for x in s["rows"] if x["period"] == "day"][0]
    assert day["period_start_local"].startswith(local_midnight.date().isoformat() + "T00:00:00+03:00")
    # the owner can switch the zone (DEC-19 is an owner decision): UTC moves the day boundary
    assert code(hq.agent("main", f"{P}/budget/settings", {"timezone": "UTC"})) == "owner_only"
    assert code(hq.owner(f"{P}/budget/settings", {"timezone": "Mars/Olympus"})) == "unknown_time_zone"
    ok(hq.owner(f"{P}/budget/settings", {"timezone": "UTC"}))
    utc_midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    b = {x["period"]: x for x in ok(hq.agent("rawaj", f"{P}/budget/check", {"agent_id": "rawaj"}))["budgets"]}
    assert Decimal(b["day"]["spent_usd"]) == sum(Decimal(c) for at, c in ((before, "1"), (after, "2")) if at >= utc_midnight)


# ── integration with the existing guards, and authority ───────────────────────────────────────────────────────────────
def test_model_usage_exhausting_a_cap_pauses_effects_and_the_kill_switch_stops_prechecks(hq):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    _cap(hq, Decimal("0.002"), agent="mizan")
    ok(_event(hq, "mizan"))
    pre = ok(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan", "tenant_id": "alpha", "task_id": t["task_id"]}))
    assert pre["reasons"] == ["budget_exhausted"]
    assert ok(_pre(hq, "mizan"))["reasons"] == ["budget_exhausted:agent:day"]
    ok(hq.owner(f"{P}/kill-switch", {"scope": "agent:mimar", "active": True, "reason": "test"}))
    assert ok(_pre(hq, "mimar"))["reasons"] == ["kill_switch_agent"]


def test_who_may_report_usage_and_precheck(hq):
    seed(hq)
    body = {"agent_id": "mizan", **SIM, "request_id": "r1", "ts": _now()}
    assert code(hq.owner(f"{P}/usage/model-events", body)) == "gateway_principals_only"
    assert code(hq.broker("mizan", f"{P}/usage/model-events", body)) == "broker_route_forbidden"
    assert code(hq.agent("mimar", f"{P}/usage/model-events", body, auto_session=False)) == "usage_of_another_agent"
    assert hq.agent("miyar", f"{P}/usage/model-events", body, gw="TD-A", auto_session=False).status_code == 403
    assert code(hq.owner(f"{P}/budget/precheck", {"agent_id": "mizan", **SIM})) == "gateway_principals_only"
    assert code(hq.agent("mimar", f"{P}/budget/precheck", {"agent_id": "mizan", **SIM}, auto_session=False)) == "usage_of_another_agent"
    assert ok(_event(hq, "miyar"))["key_scope"] == "domain"                                  # TD-B reports its own usage
    assert code(hq.agent("mizan", f"{P}/usage/summary", {"agent_id": "mimar"})) == "usage_of_another_agent"


def test_a_bound_session_attributes_usage_to_its_task_and_an_unbound_one_still_counts(hq, owner_sql):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    key = "hook:hq:" + uuid.uuid4().hex[:12]
    ok(hq.owner(f"{P}/sessions/bind", {"agent_id": "mizan", "session_key": key, "tenant_id": "alpha", "task_id": t["task_id"]}))
    e = ok(_event(hq, "mizan", session_key=key))
    assert (e["tenant_id"], e["task_id"]) == ("alpha", t["task_id"])
    e = ok(_event(hq, "mizan", session_key="hook:hq:not-bound-any-more"))
    assert (e["tenant_id"], e["task_id"]) == (None, None)
    assert owner_sql.execute("SELECT count(*) FROM hq.model_usage_events WHERE agent_id = 'mizan'").fetchone()[0] == 2
