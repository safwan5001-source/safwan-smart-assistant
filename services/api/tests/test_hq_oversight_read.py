"""HQ track 0014: the oversight READ-ONLY cross-tenant access as a SPECIFIC-SCOPE delegation (owner decision 2026-12-02).

An oversight agent (miyar / haseen, TD-B) reads audit events of OTHER tenants only through an owner-issued, revocable grant naming the
tenants, the event classes, the data window, the row cap and the expiry. No grant (or an expired / revoked / foreign one) means nothing;
TD-A principals are refused and the refusal is audited; no wildcard tenant; every successful read is itself audited and rate-limited;
the existing POST /audit/list is unchanged.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import OWNER, P, agent_principal, as_principal, bind, code, new_task, ok, seed, session_for, start

REDUCED = {"seq", "at", "tenant_id", "task_id", "agent_id", "action", "class", "outcome", "risk", "hash"}


def window(back_h=24, fwd_h=1):
    now = datetime.now(timezone.utc)
    return (now - timedelta(hours=back_h)).isoformat(), (now + timedelta(hours=fwd_h)).isoformat()


def mk(hq, grantee="miyar", tenants=("alpha",), classes=("task",), detail=False, max_rows=50, ttl=3600, win=None, reason="annual review",
       max_total_rows=5000, max_calls=500, **kw):
    wf, wt = win or window()
    return hq.owner(f"{P}/oversight/read-grants", {"grantee": grantee, "tenant_ids": list(tenants), "event_classes": list(classes),
                                                   "allow_detail": detail, "window_from": wf, "window_to": wt, "max_rows": max_rows,
                                                   "max_total_rows": max_total_rows, "max_calls": max_calls,
                                                   "ttl_seconds": ttl, "reason": reason, **kw})


def grant(hq, **kw):
    return ok(mk(hq, **kw))["grant_id"]


AUDIT_TENANT = {"miyar": "alpha", "haseen": "beta"}     # round 4: the audit task must be in one of the grant's tenants


def audit_binding(hq, agent):
    """(A) the overseer's LIVE session binding to an AUDIT task (audit_request, assigned by the owner): (session key, tenant, task id).
    miyar audits from an alpha task, haseen from a beta task. Cached per client; created once per test (the `world` fixture does it for
    miyar and haseen). Bound by the owner with a random key; the dispatcher's production path is tested in round 4 below."""
    cache = hq.__dict__.setdefault("_audit_bindings", {})
    if agent not in cache:
        tenant = AUDIT_TENANT[agent]
        t = ok(hq.owner(f"{P}/tasks/delegate", {"tenant_id": tenant, "title": f"audit by {agent}", "assignee": agent, "brief": "audit the trail",
                                                "idempotency_key": "audit-" + uuid4().hex[:12], "kind": "audit_request"}))["task"]
        ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": tenant, "task_id": t["task_id"], "to_state": "in_progress"}))
        cache[agent] = (bind(hq, t), tenant, t["task_id"])
    return cache[agent]


def read(hq, agent, gid, **kw):
    body = {"grant_id": gid, **kw}
    if "session_key" not in body and agent in ("miyar", "haseen"):
        body["session_key"] = audit_binding(hq, agent)[0]
    if body.get("session_key") is None:
        body.pop("session_key", None)
    return hq.agent(agent, f"{P}/audit/oversight-read", body, auto_session=False)


def rows(owner_sql, sql, *params):
    return owner_sql.execute(sql, params).fetchall()


def make_events(hq, n_alpha=3, n_beta=2):
    for i in range(n_alpha):
        new_task(hq, tenant="alpha", assignee="mizan", title=f"alpha task {i}")
    for i in range(n_beta):
        new_task(hq, tenant="beta", assignee="rawaj", title=f"beta task {i}")


@pytest.fixture
def world(hq, owner_sql):
    seed(hq)
    ok(hq.owner(f"{P}/tenants", {"tenant_id": "gamma", "display_name": "Gamma"}))      # miyar has NO tenant access to gamma
    make_events(hq)
    new_task(hq, tenant="gamma", assignee=None, title="gamma task")
    audit_binding(hq, "miyar")
    audit_binding(hq, "haseen")
    return hq


def test_read_is_limited_to_the_grants_tenants_classes_and_reduced(world, owner_sql):
    hq = world
    gid = grant(hq, tenants=("alpha", "gamma"), classes=("task",))
    r = ok(read(hq, "miyar", gid))
    assert r["reference_data"] is True and r["grant_id"] == gid and r["more"] is False
    assert r["events"] and {e["tenant_id"] for e in r["events"]} == {"alpha", "gamma"}                 # gamma: no tenant access needed, the grant IS the authority
    assert all(set(e) == REDUCED for e in r["events"])                                                 # no detail, actor, gateway, digest, effect
    assert {e["class"] for e in r["events"]} == {"task"} and all(e["action"].startswith("task.") for e in r["events"])
    expect = rows(owner_sql, "SELECT count(*) FROM hq.audit_events WHERE tenant_id IN ('alpha', 'gamma') AND split_part(action, '.', 1) = 'task'")[0][0]
    assert r["returned"] == len(r["events"]) == expect
    seqs = [e["seq"] for e in r["events"]]
    assert seqs == sorted(seqs, reverse=True)
    # beta, other classes, platform-wide rows: nothing
    assert "beta" not in {e["tenant_id"] for e in r["events"]}
    owner_sql.execute("SELECT hq.audit_append('owner', NULL, NULL, NULL, NULL, 'task.platform_wide', NULL, NULL, 'ok', NULL, '{}')")
    assert all(e["tenant_id"] is not None and e["action"] != "task.platform_wide" for e in ok(read(hq, "miyar", gid))["events"])
    # the use itself is audited (who, which grant, how many rows) and recorded: one aggregate event (no tenant) AND one event per tenant
    # read, so each tenant's own trail shows it (review L)
    a = rows(owner_sql, "SELECT actor, gateway, agent_id, tenant_id, outcome, detail FROM hq.audit_events WHERE action = 'oversight.read'"
                        " AND tenant_id IS NULL ORDER BY seq")
    assert len(a) == 2 and a[0][:5] == ("agent:miyar", "TD-B", "miyar", None, "ok")
    assert a[0][5]["grant"] == gid and a[0][5]["rows"] == expect and a[0][5]["tenants"] == ["alpha", "gamma"] and a[0][5]["detail"] is False
    assert "alpha task" not in str(a[0][5])
    per = rows(owner_sql, "SELECT tenant_id, detail FROM hq.audit_events WHERE action = 'oversight.read' AND tenant_id IS NOT NULL ORDER BY seq")
    assert sorted({t for t, _ in per}) == ["alpha", "gamma"] and len(per) == 4
    got = {t: d["rows"] for t, d in per[:2]}
    assert got == {t: sum(1 for e in r["events"] if e["tenant_id"] == t) for t in ("alpha", "gamma")} and per[0][1]["grant"] == gid
    assert all(d["aggregate_seq"] for _, d in per)
    u = rows(owner_sql, "SELECT grant_id::text, agent_id, rows_returned, detail_returned FROM hq.oversight_read_uses ORDER BY use_id")
    assert u[0] == (gid, "miyar", expect, False) and len(u) == 2
    assert ok(hq.owner(f"{P}/oversight/verify", None, method="GET"))["ok"] is True                    # the hash chain still verifies


def test_requests_outside_the_grant_are_refused_not_narrowed(world):
    hq = world
    gid = grant(hq, tenants=("alpha",), classes=("task", "grant"))
    assert code(read(hq, "miyar", gid, tenant_ids=["beta"])) == "tenant_not_in_grant"
    assert code(read(hq, "miyar", gid, tenant_ids=["alpha", "beta"])) == "tenant_not_in_grant"
    assert code(read(hq, "miyar", gid, event_classes=["effect"])) == "event_class_not_in_grant"
    assert code(read(hq, "miyar", gid, include_detail=True)) == "detail_not_in_grant"
    for wild in ("*", "%", "alpha*", ".*", "alpha,beta", "ALPHA", "a"):
        assert read(hq, "miyar", gid, tenant_ids=[wild]).status_code == 422, wild                   # no wildcard, ever
    assert read(hq, "miyar", gid, tenant_ids=[]).status_code == 422 and read(hq, "miyar", gid, event_classes=[]).status_code == 422
    assert read(hq, "miyar", gid, event_classes=["agent"]).status_code == 422                       # not even a known class
    assert read(hq, "miyar", gid, limit=0).status_code == 422 and read(hq, "miyar", gid, limit=201).status_code == 422     # (schema)
    assert read(hq, "miyar", gid, tenant_id="alpha").status_code == 422 and read(hq, "miyar", gid, task_id=str(uuid4())).status_code == 422
    assert ok(read(hq, "miyar", gid, tenant_ids=["alpha"], event_classes=["task"], limit=5))["row_cap"] == 5


def test_detail_only_when_the_grant_allows_and_the_caller_asks(world):
    hq = world
    gid = grant(hq, detail=True)
    assert all("detail" not in e for e in ok(read(hq, "miyar", gid))["events"])
    r = ok(read(hq, "miyar", gid, include_detail=True))
    assert r["detail"] is True and all(isinstance(e["detail"], dict) for e in r["events"])


def test_grants_are_bound_to_their_grantee_and_unknown_grants_read_nothing(world):
    hq = world
    gid = grant(hq, grantee="miyar")
    assert code(read(hq, "haseen", gid)) == "oversight_read_grant_not_found"                         # haseen cannot use miyar's grant
    assert code(read(hq, "miyar", str(uuid4()))) == "oversight_read_grant_not_found"                   # no grant => nothing
    hid = grant(hq, grantee="haseen", tenants=("beta",))
    assert {e["tenant_id"] for e in ok(read(hq, "haseen", hid))["events"]} == {"beta"}
    assert code(read(hq, "miyar", hid)) == "oversight_read_grant_not_found"


def test_td_a_owner_broker_dispatcher_are_refused_and_the_refusal_is_audited(world, owner_sql):
    hq = world
    gid = grant(hq)
    for agent in ("mizan", "mimar", "main", "rawaj"):
        r = read(hq, agent, gid)
        assert (r.status_code, code(r)) == (403, "oversight_endpoint_forbidden"), agent
    assert code(hq.owner(f"{P}/audit/oversight-read", {"grant_id": gid})) == "oversight_endpoint_forbidden"
    assert code(hq.broker("mizan", f"{P}/audit/oversight-read", {"grant_id": gid}, auto_session=False)) == "broker_route_forbidden"
    assert code(hq.dispatcher(f"{P}/audit/oversight-read", {"grant_id": gid})) == "dispatcher_route_forbidden"
    refused = rows(owner_sql, "SELECT agent_id, outcome FROM hq.audit_events WHERE action = 'refused.oversight_read' ORDER BY seq")
    assert [r[0] for r in refused if r[0]] == ["mizan", "mimar", "main", "rawaj"] and {r[1] for r in refused} == {"refused:oversight_endpoint_forbidden"}
    assert rows(owner_sql, "SELECT count(*) FROM hq.oversight_read_uses")[0][0] == 0
    # a TD-A agent cannot even see grants, create or revoke them
    assert code(hq.agent("mizan", f"{P}/oversight/read-grants/list", {})) == "oversight_endpoint_forbidden"
    assert hq.agent("mizan", f"{P}/oversight/read-grants", {"grantee": "miyar", "tenant_ids": ["alpha"], "event_classes": ["task"],
                                                            "window_from": window()[0], "window_to": window()[1], "ttl_seconds": 600,
                                                            "reason": "x"}).status_code == 403
    assert hq.agent("main", f"{P}/oversight/read-grants/revoke", {"grant_id": gid, "reason": "x"}).status_code == 403


def test_overseers_cannot_issue_widen_or_revoke_their_own_access(world, hq_db):
    hq = world
    gid = grant(hq)
    for agent in ("miyar", "haseen"):
        r = hq.agent(agent, f"{P}/oversight/read-grants", {"grantee": agent, "tenant_ids": ["alpha", "beta"], "event_classes": ["task"],
                                                           "window_from": window()[0], "window_to": window()[1], "ttl_seconds": 600, "reason": "x"})
        assert (r.status_code, code(r)) == (403, "owner_only")
        assert code(hq.agent(agent, f"{P}/oversight/read-grants/revoke", {"grant_id": gid, "reason": "x"})) == "owner_only"
    # raw SQL as miyar: cannot insert a grant (RLS), change one (0 rows), or call the read function for another agent's grant
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as c:
        assert c.execute("SELECT count(*) FROM hq.oversight_read_grants").fetchone()[0] == 1
        assert c.execute("UPDATE hq.oversight_read_grants SET status = 'revoked', revoked_by = 'owner:x', revoked_at = now()").rowcount == 0
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("UPDATE hq.oversight_read_grants SET max_rows = 200")                                  # no column grant at all
    with as_principal(hq_db.runtime_dsn, agent_principal("haseen")) as c:
        assert c.execute("SELECT count(*) FROM hq.oversight_read_grants").fetchone()[0] == 0           # another overseer's grant: invisible
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("INSERT INTO hq.oversight_read_grants (grantee, tenant_ids, event_classes, window_from, window_to, max_rows, max_total_rows,"
                  " max_calls, reason, expires_at, created_by) VALUES ('miyar', ARRAY['alpha','beta'], ARRAY['task'], now() - interval '1 day', now(),"
                  " 200, 200, 5, 'self', now() + interval '1 day', 'owner:x')")
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("SELECT hq.oversight_read(%s, NULL, NULL, 10, NULL, false, 'alpha', %s)", (gid, str(uuid4())))   # TD-A calling the definer directly
    with as_principal(hq_db.runtime_dsn, agent_principal("haseen")) as c, pytest.raises(psycopg.Error) as e:
        c.execute("SELECT hq.oversight_read(%s, NULL, NULL, 10, NULL, false, %s, %s)", (gid, *audit_binding(hq, "haseen")[1:]))   # the wrong overseer, directly
    assert getattr(e.value, "sqlstate", None) == "HQ404"


def test_expired_not_yet_valid_and_revoked_grants_read_nothing(world, owner_sql):
    hq = world
    g_exp, g_future, g_rev = grant(hq), grant(hq), grant(hq)
    owner_sql.execute("SET session_replication_role = replica")                                          # only to move the clock
    owner_sql.execute("UPDATE hq.oversight_read_grants SET valid_from = now() - interval '2 days', expires_at = now() - interval '1 hour' WHERE grant_id = %s", (g_exp,))
    owner_sql.execute("UPDATE hq.oversight_read_grants SET valid_from = now() + interval '1 hour', expires_at = now() + interval '2 hours' WHERE grant_id = %s", (g_future,))
    owner_sql.execute("SET session_replication_role = origin")
    ok(hq.owner(f"{P}/oversight/read-grants/revoke", {"grant_id": g_rev, "reason": "no longer needed"}))
    for g in (g_exp, g_future, g_rev):
        r = read(hq, "miyar", g)
        assert (r.status_code, code(r)) == (403, "oversight_read_grant_not_active")
    assert rows(owner_sql, "SELECT count(*) FROM hq.oversight_read_uses")[0][0] == 0
    assert rows(owner_sql, "SELECT count(*) FROM hq.audit_events WHERE action = 'oversight.read'")[0][0] == 0
    assert rows(owner_sql, "SELECT count(*) FROM hq.audit_events WHERE action = 'refused.oversight_read'")[0][0] == 3


def test_revocation_is_immediate_final_and_audited(world, owner_sql):
    hq = world
    gid = grant(hq)
    assert ok(read(hq, "miyar", gid))["returned"] > 0
    rv = ok(hq.owner(f"{P}/oversight/read-grants/revoke", {"grant_id": gid, "reason": "review finished"}))
    assert rv["status"] == "revoked" and rv["active"] is False and rv["revoke_reason"] == "review finished"
    assert code(read(hq, "miyar", gid)) == "oversight_read_grant_not_active"
    assert code(hq.owner(f"{P}/oversight/read-grants/revoke", {"grant_id": gid, "reason": "again"})) == "oversight_read_grant_not_active"
    assert code(hq.owner(f"{P}/oversight/read-grants/revoke", {"grant_id": str(uuid4()), "reason": "x"})) == "oversight_read_grant_not_found"
    assert [r[0] for r in rows(owner_sql, "SELECT outcome FROM hq.audit_events WHERE action = 'oversight_read_grant.revoke'")] == ["revoked"]
    with pytest.raises(psycopg.errors.Error):                                                             # revocation is irreversible, even for the superuser
        owner_sql.execute("UPDATE hq.oversight_read_grants SET status = 'active', revoked_at = NULL, revoked_by = NULL")


def test_grant_creation_validation(world, owner_sql):
    hq = world
    assert code(mk(hq, tenants=("alpha", "nope"))) == "unknown_tenant"
    for bad in ("*", "alpha*", "%", "ALPHA", "al pha"):
        assert mk(hq, tenants=(bad,)).status_code == 422, bad
    assert mk(hq, tenants=()).status_code == 422 and mk(hq, tenants=tuple(f"t{i}x" for i in range(11))).status_code == 422
    assert mk(hq, grantee="mizan").status_code == 422 and mk(hq, grantee="main").status_code == 422     # overseers only
    assert mk(hq, classes=("agent",)).status_code == 422 and mk(hq, classes=("tenant",)).status_code == 422 and mk(hq, classes=()).status_code == 422
    assert mk(hq, max_rows=201).status_code == 422 and mk(hq, max_rows=0).status_code == 422
    assert code(mk(hq, max_rows=50, max_total_rows=49)) == "oversight_grant_limits_out_of_range"                # a total below one call
    assert mk(hq, max_total_rows=100_001).status_code == 422 and mk(hq, max_total_rows=0).status_code == 422
    assert mk(hq, max_calls=0).status_code == 422 and mk(hq, max_calls=1001).status_code == 422
    assert mk(hq, ttl=30 * 24 * 3600 + 1).status_code == 422 and mk(hq, ttl=59).status_code == 422
    now = datetime.now(timezone.utc)
    assert code(mk(hq, win=((now - timedelta(days=91)).isoformat(), now.isoformat()))) == "window_invalid"
    assert code(mk(hq, win=(now.isoformat(), (now - timedelta(hours=1)).isoformat()))) == "window_invalid"
    assert code(mk(hq, win=("2026-01-01T00:00:00", "2026-01-02T00:00:00"))) == "window_needs_timezone"
    assert code(mk(hq, reason="a‮b")) == "reason_invalid"
    assert mk(hq, bogus=1).status_code == 422
    g = ok(mk(hq, tenants=("beta", "alpha", "alpha"), classes=("task", "task", "grant")))
    assert g["tenant_ids"] == ["alpha", "beta"] and g["event_classes"] == ["grant", "task"] and g["status"] == "active" and g["active"] is True
    assert rows(owner_sql, "SELECT count(*) FROM hq.oversight_read_grants")[0][0] == 1
    a = rows(owner_sql, "SELECT detail FROM hq.audit_events WHERE action = 'oversight_read_grant.create'")[0][0]
    assert a["grantee"] == "miyar" and a["tenants"] == ["alpha", "beta"] and a["max_rows"] == 50 and a["max_total_rows"] == 5000 and a["max_calls"] == 500
    for sql in ("UPDATE hq.oversight_read_grants SET tenant_ids = ARRAY['alpha', 'beta', 'gamma']", "UPDATE hq.oversight_read_grants SET max_rows = 200",
                "UPDATE hq.oversight_read_grants SET expires_at = expires_at + interval '1 day'", "DELETE FROM hq.oversight_read_grants",
                "TRUNCATE hq.oversight_read_grants CASCADE", "TRUNCATE hq.oversight_read_uses"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):                                          # a grant is never widened or deleted
            owner_sql.execute(sql)
    with pytest.raises(psycopg.errors.CheckViolation):                                                      # not even by SQL: no wildcard, 30 days, 200 rows
        owner_sql.execute("INSERT INTO hq.oversight_read_grants (grantee, tenant_ids, event_classes, window_from, window_to, max_rows, max_total_rows,"
                          " max_calls, reason, expires_at, created_by) VALUES ('miyar', ARRAY['*'], ARRAY['task'], now() - interval '1 day', now(), 5, 5, 5, 'r',"
                          " now() + interval '1 day', 'owner:x')")


def test_row_cap_and_pagination(world, owner_sql):
    hq = world
    make_events(hq, n_alpha=6, n_beta=0)
    gid = grant(hq, max_rows=3)
    total = rows(owner_sql, "SELECT count(*) FROM hq.audit_events WHERE tenant_id = 'alpha' AND split_part(action, '.', 1) = 'task'")[0][0]
    assert total > 6
    first = ok(read(hq, "miyar", gid))
    assert first["returned"] == 3 and first["more"] is True and first["row_cap"] == 3
    r = read(hq, "miyar", gid, limit=200)                                                                   # a bigger ask is REFUSED, not narrowed
    assert (r.status_code, code(r)) == (403, "limit_above_grant")
    assert (read(hq, "miyar", gid, limit=4).status_code, code(read(hq, "miyar", gid, limit=4))) == (403, "limit_above_grant")
    assert ok(read(hq, "miyar", gid, limit=2))["returned"] == 2
    seen, cursor, calls = [], None, 0
    while True:
        page = ok(read(hq, "miyar", gid, **({"before_seq": cursor} if cursor else {})))
        seen += [e["seq"] for e in page["events"]]
        calls += 1
        if not page["more"]:
            break
        assert page["next_before_seq"] == page["events"][-1]["seq"]
        cursor = page["next_before_seq"]
    assert len(seen) == total == len(set(seen)) and seen == sorted(seen, reverse=True) and calls == -(-total // 3)
    assert rows(owner_sql, "SELECT sum(rows_returned) FROM hq.oversight_read_uses WHERE grant_id = %s", gid)[0][0] == 3 + 2 + total


def test_data_window(world, owner_sql):
    hq = world
    now = datetime.now(timezone.utc)
    past = grant(hq, win=((now - timedelta(days=10)).isoformat(), (now - timedelta(days=5)).isoformat()))
    future = grant(hq, win=((now + timedelta(days=1)).isoformat(), (now + timedelta(days=2)).isoformat()))
    assert ok(read(hq, "miyar", past))["events"] == [] and ok(read(hq, "miyar", future))["events"] == []
    gid = grant(hq)
    first = ok(read(hq, "miyar", gid))["events"]
    assert first
    # events before the window's start are invisible even for a valid grant (window starts after the first rows)
    cut = rows(owner_sql, "SELECT at FROM hq.audit_events WHERE tenant_id = 'alpha' AND action = 'task.create' ORDER BY seq LIMIT 1 OFFSET 1")[0][0]
    late = grant(hq, win=((cut).isoformat(), (now + timedelta(hours=1)).isoformat()))
    got = ok(read(hq, "miyar", late))["events"]
    assert 0 < len(got) <= len(first) and all(e["at"] >= cut.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") for e in got)


def test_rate_limit_per_grant(world, owner_sql):
    hq = world
    gid, other = grant(hq), grant(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'oversight_reads_per_grant_per_minute'")
    ok(read(hq, "miyar", gid))
    ok(read(hq, "miyar", gid))
    r = read(hq, "miyar", gid)
    assert (r.status_code, code(r)) == (429, "oversight_read_rate_limited")
    ok(read(hq, "miyar", other))                                                                          # limits are per grant
    assert rows(owner_sql, "SELECT count(*) FROM hq.oversight_read_uses WHERE grant_id = %s", gid)[0][0] == 2   # a refused call is not a use
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'oversight_reads_per_grant_per_hour'")
    owner_sql.execute("UPDATE hq.limits SET value = 100 WHERE name = 'oversight_reads_per_grant_per_minute'")
    assert code(read(hq, "miyar", gid)) == "oversight_read_rate_limited"


def test_list_grants_owner_all_overseer_own(world):
    hq = world
    g1, g2 = grant(hq, grantee="miyar"), grant(hq, grantee="haseen", tenants=("beta",))
    ok(read(hq, "miyar", g1))
    allg = ok(hq.owner(f"{P}/oversight/read-grants/list", {}))["grants"]
    assert {g["grant_id"] for g in allg} == {g1, g2} and {g["grant_id"]: g["uses"] for g in allg}[g1] == 1 and {g["grant_id"]: g["rows_used"] for g in allg}[g2] == 0
    assert [g["grant_id"] for g in ok(hq.owner(f"{P}/oversight/read-grants/list", {"grantee": "haseen"}))["grants"]] == [g2]
    mine = ok(hq.agent("miyar", f"{P}/oversight/read-grants/list", {"session_key": audit_binding(hq, "miyar")[0]}))["grants"]
    assert [g["grant_id"] for g in mine] == [g1] and mine[0]["created_by"] == "owner" and mine[0]["tenant_ids"] == ["alpha"]
    assert code(hq.agent("miyar", f"{P}/oversight/read-grants/list", {"grantee": "haseen", "session_key": audit_binding(hq, "miyar")[0]})) == "oversight_grants_of_another_agent"
    ok(hq.owner(f"{P}/oversight/read-grants/revoke", {"grant_id": g1, "reason": "done"}))
    assert ok(hq.agent("miyar", f"{P}/oversight/read-grants/list", {"active_only": True, "session_key": audit_binding(hq, "miyar")[0]}))["grants"] == []


def test_audit_list_is_strictly_per_tenant_and_the_all_tenants_switch_is_gone(world, owner_sql, hq_db):
    """Owner decision 2026-12-02 (migration 0015): /audit/list can never return another tenant's events to an overseer."""
    hq = world
    before = ok(hq.agent("miyar", f"{P}/audit/list", {"limit": 500}))["events"]
    assert before and any(e["tenant_id"] == "beta" for e in before) and any("detail" in e and "actor" in e for e in before)   # unchanged: full rows, tenants it reads
    grant(hq)                                                                                                    # a read grant changes nothing here
    assert code(hq.agent("mizan", f"{P}/audit/list", {"limit": 5})) == "oversight_endpoint_forbidden"
    for agent in ("miyar", "haseen"):
        evs = ok(hq.agent(agent, f"{P}/audit/list", {"limit": 500}))["events"]
        assert {e["tenant_id"] for e in evs} <= {None, "alpha", "beta"}                                          # miyar / haseen have no access to gamma
        assert "gamma" not in {e["tenant_id"] for e in evs}
    assert rows(owner_sql, "SELECT count(*) FROM hq.audit_events WHERE tenant_id = 'gamma'")[0][0] > 0           # ... although gamma events exist
    for sql in ("SELECT count(*) FROM hq.audit_events WHERE tenant_id = 'gamma'", "SELECT count(*) FROM hq.oversight_alerts WHERE tenant_id = 'gamma'",
                "SELECT count(*) FROM hq.gateway_tool_events WHERE tenant_id = 'gamma'", "SELECT count(*) FROM hq.oversight_holds WHERE tenant_id = 'gamma'"):
        with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as c:                                      # RLS alone
            assert c.execute(sql).fetchone()[0] == 0
    # no switch: no table, no route, no flag in the function
    assert owner_sql.execute("SELECT to_regclass('hq.oversight_scopes')").fetchone()[0] is None
    assert "all_tenants" not in owner_sql.execute("SELECT prosrc FROM pg_proc WHERE proname = 'oversight_can_see'").fetchone()[0]
    assert hq.owner(f"{P}/oversight/scope", {"agent_id": "miyar", "all_tenants": True}).status_code in (404, 405)
    assert hq.agent("miyar", f"{P}/oversight/scope", {"agent_id": "miyar", "all_tenants": True}).status_code in (404, 405)


def test_no_grant_means_nothing_even_with_tenant_access(world):
    hq = world
    # miyar can read alpha / beta through /audit/list (tenant access), but the oversight route needs a grant naming them
    assert code(read(hq, "miyar", str(uuid4()), tenant_ids=["alpha"])) == "oversight_read_grant_not_found"
    assert hq.agent("miyar", f"{P}/audit/oversight-read", {}, auto_session=False).status_code == 422             # grant_id is mandatory


# ═══════════════════════════ round 2 (independent review): budgets, direct SQL, concurrency, per-grantee limits ═══════════════════════
def call(dsn, agent, sql, params=()):
    """One statement as `agent` in its own connection and transaction. Returns ('ok', value) or ('err', sqlstate)."""
    try:
        with as_principal(dsn, agent_principal(agent)) as c:
            row = c.execute(sql, params).fetchone()
            return "ok", (row[0] if row else None)
    except psycopg.Error as exc:
        return "err", getattr(exc, "sqlstate", None) or type(exc).__name__


READ_SQL = "SELECT hq.oversight_read(%s, %s, %s, %s, %s, %s, %s, %s)"


def rcall(hq, dsn, agent, params6):
    """hq.oversight_read called directly: the six request arguments + the caller's audit-task binding (tenant, task)."""
    if agent in ("miyar", "haseen"):
        _, tenant, task = audit_binding(hq, agent)
    else:
        tenant, task = "alpha", str(uuid4())
    return call(dsn, agent, READ_SQL, (*params6, tenant, task))


def test_definer_called_directly_refuses_everything_outside_the_grant(world, hq_db):
    """Review L (weak tests): the API's schema validation hides the SQL layer, so call the definer itself with out-of-grant inputs."""
    hq = world
    gid = grant(hq, tenants=("alpha",), classes=("task",), max_rows=3)
    d = hq_db.runtime_dsn
    assert rcall(hq, d, "miyar", (gid, ["beta"], None, None, None, False)) == ("err", "HQ422")                 # tenant outside
    assert rcall(hq, d, "miyar", (gid, ["*"], None, None, None, False)) == ("err", "HQ422")                    # a wildcard is just an unknown tenant
    assert rcall(hq, d, "miyar", (gid, ["alpha", "gamma"], None, None, None, False)) == ("err", "HQ422")
    assert rcall(hq, d, "miyar", (gid, None, ["effect"], None, None, False)) == ("err", "HQ422")               # class outside
    assert rcall(hq, d, "miyar", (gid, None, None, None, None, True)) == ("err", "HQ422")                      # detail outside
    assert rcall(hq, d, "miyar", (gid, None, None, 4, None, False)) == ("err", "HQ422")                        # limit above the grant: REFUSED
    assert rcall(hq, d, "miyar", (gid, None, None, 0, None, False)) == ("err", "HQ422")
    assert rcall(hq, d, "miyar", (gid, [], None, None, None, False)) == ("err", "HQ422")                       # an empty list never means "everything"
    assert rcall(hq, d, "miyar", (gid, None, [], None, None, False)) == ("err", "HQ422")
    assert rcall(hq, d, "miyar", (str(uuid4()), None, None, None, None, False)) == ("err", "HQ404")
    assert rcall(hq, d, "haseen", (gid, None, None, None, None, False)) == ("err", "HQ404")                    # another overseer's grant
    assert rcall(hq, d, "mizan", (gid, None, None, None, None, False)) == ("err", "42501")                     # TD-A: insufficient privilege
    assert rcall(hq, d, "main", (gid, None, None, None, None, False)) == ("err", "42501")
    kind, res = rcall(hq, d, "miyar", (gid, ["alpha"], ["task"], 3, None, False))
    assert kind == "ok" and res["returned"] <= 3 and {e["tenant_id"] for e in res["events"]} == {"alpha"}


def test_the_api_refuses_an_empty_list_and_a_limit_above_the_grant(world):
    hq = world
    gid = grant(hq, max_rows=3)
    assert read(hq, "miyar", gid, tenant_ids=[]).status_code == 422 and read(hq, "miyar", gid, event_classes=[]).status_code == 422
    r = read(hq, "miyar", gid, limit=4)
    assert (r.status_code, code(r)) == (403, "limit_above_grant")
    assert ok(read(hq, "miyar", gid, limit=3))["returned"] == 3


def test_grant_lifetime_budgets_rows_and_calls(world, owner_sql):
    """Review M: max_rows bounds a CALL, not the data a grant (or a stolen TD-B key) can pull: total rows and total calls do."""
    hq = world
    make_events(hq, n_alpha=6, n_beta=0)
    g_rows = grant(hq, max_rows=3, max_total_rows=5)
    r1, r2 = ok(read(hq, "miyar", g_rows)), ok(read(hq, "miyar", g_rows))
    assert r1["returned"] == 3 and r2["returned"] == 2 and r2["more"] is True and r2["budget"]["rows_used"] == 5          # the last call is truncated
    r3 = read(hq, "miyar", g_rows)
    assert (r3.status_code, code(r3)) == (403, "oversight_read_budget_exhausted")
    g_calls = grant(hq, max_rows=2, max_total_rows=1000, max_calls=2)
    ok(read(hq, "miyar", g_calls))
    assert ok(read(hq, "miyar", g_calls))["budget"] == {"calls_used": 2, "calls_max": 2, "rows_used": 4, "rows_max": 1000}
    assert code(read(hq, "miyar", g_calls)) == "oversight_read_budget_exhausted"
    assert rows(owner_sql, "SELECT count(*) FROM hq.oversight_read_uses")[0][0] == 4                                          # refusals are not uses
    mine = {g["grant_id"]: g for g in ok(hq.agent("miyar", f"{P}/oversight/read-grants/list", {"session_key": audit_binding(hq, "miyar")[0]}))["grants"]}
    assert mine[g_rows]["rows_used"] == 5 and mine[g_rows]["max_total_rows"] == 5 and mine[g_calls]["max_calls"] == 2


def test_budget_is_exact_under_concurrent_reads(world, owner_sql, hq_db):
    """Review L: real two-connection concurrency: 8 simultaneous reads against a 3-call budget -> exactly 3 succeed."""
    hq = world
    owner_sql.execute("UPDATE hq.limits SET value = 1000 WHERE name LIKE 'oversight_reads_per_%'")
    gid = grant(hq, max_rows=2, max_total_rows=1000, max_calls=3)
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda _: rcall(hq, hq_db.runtime_dsn, "miyar", (gid, None, None, None, None, False)), range(8)))
    assert sorted(k for k, _ in res).count("ok") == 3 and [v for k, v in res if k == "err"] == ["HQ403"] * 5
    assert rows(owner_sql, "SELECT count(*), sum(rows_returned) FROM hq.oversight_read_uses WHERE grant_id = %s", gid)[0] == (3, 6)
    gid2 = grant(hq, max_rows=2, max_total_rows=5, max_calls=100)                                                           # total rows, the same way
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda _: rcall(hq, hq_db.runtime_dsn, "miyar", (gid2, None, None, None, None, False)), range(8)))
    assert rows(owner_sql, "SELECT sum(rows_returned) FROM hq.oversight_read_uses WHERE grant_id = %s", gid2)[0][0] == 5


def test_rate_limit_is_exact_under_concurrency_and_aggregated_per_grantee(world, owner_sql, hq_db):
    hq = world
    owner_sql.execute("UPDATE hq.limits SET value = 4 WHERE name = 'oversight_reads_per_grant_per_minute'")
    gid = grant(hq)
    with ThreadPoolExecutor(10) as ex:
        res = list(ex.map(lambda _: rcall(hq, hq_db.runtime_dsn, "miyar", (gid, None, None, 5, None, False)), range(10)))
    assert [k for k, _ in res].count("ok") == 4 and [v for k, v in res if k == "err"] == ["HQ429"] * 6
    # overlapping grants do not add up: the grantee's aggregate limit applies across all of its grants
    owner_sql.execute("UPDATE hq.limits SET value = 1000 WHERE name = 'oversight_reads_per_grant_per_minute'")
    owner_sql.execute("UPDATE hq.limits SET value = 5 WHERE name = 'oversight_reads_per_grantee_per_minute'")
    g2, g3 = grant(hq), grant(hq)
    out = [read(hq, "miyar", g).status_code for g in (g2, g3, g2, g3)]
    assert out == [200, 429, 429, 429]                                      # 4 reads of the first grant + 1 = 5 already used in this minute
    assert ok(read(hq, "haseen", grant(hq, grantee="haseen", tenants=("beta",))))["returned"] > 0       # another grantee has its own


def test_a_read_in_flight_finishes_before_the_revocation_commits(world, owner_sql, hq_db):
    """Review L (TOCTOU): the read holds the grant row FOR SHARE, so the owner's revoke waits for it; a read that starts after the
    revoke is refused. (The claim is "no read STARTS after the revoke commits", not "a running read is cut off".)"""
    hq = world
    gid = grant(hq)
    events: dict[str, float] = {}
    revoke_sql = "UPDATE hq.oversight_read_grants SET status = 'revoked', revoked_by = 'owner:x', revoked_at = now() WHERE grant_id = %s"

    def revoker():
        with as_principal(hq_db.runtime_dsn, OWNER) as c:
            c.execute(revoke_sql, (gid,))
        events["revoked"] = time.monotonic()

    a = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
    from app.hq.db import hq_transaction
    try:
        with hq_transaction(a, agent_principal("miyar")):
            res = a.execute(READ_SQL, (gid, None, None, None, None, False, audit_binding(hq, 'miyar')[1], audit_binding(hq, 'miyar')[2])).fetchone()[0]
            assert res["returned"] > 0
            t = threading.Thread(target=revoker)
            t.start()
            time.sleep(0.8)
            assert "revoked" not in events and t.is_alive()                  # blocked behind the in-flight read
            events["read_done"] = time.monotonic()
        t.join(10)
    finally:
        a.close()
    assert events["revoked"] > events["read_done"]
    assert rcall(hq, hq_db.runtime_dsn, "miyar", (gid, None, None, None, None, False)) == ("err", "HQ403")
    assert rows(owner_sql, "SELECT count(*) FROM hq.oversight_read_uses WHERE grant_id = %s", gid)[0][0] == 1
    assert rows(owner_sql, "SELECT bool_and(u.at <= g.revoked_at) FROM hq.oversight_read_uses u JOIN hq.oversight_read_grants g USING (grant_id)")[0][0]


def test_per_tenant_trail_shows_the_read_to_the_owner(world, owner_sql):
    hq = world
    gid = grant(hq, tenants=("alpha", "beta"))
    ok(read(hq, "miyar", gid))
    per = [(e["tenant_id"], e["action"], e["outcome"]) for e in ok(hq.owner(f"{P}/audit/list", {"limit": 500}))["events"]
           if e["action"] == "oversight.read" and e["tenant_id"]]
    assert sorted(per) == [("alpha", "oversight.read", "ok"), ("beta", "oversight.read", "ok")]


# ═══════════════════════════ round 3 (owner decision 2026-12-02, A): a live audit-task binding is required ═══════════════════════
def test_a_stolen_overseer_key_alone_reads_nothing(world, owner_sql, hq_db):
    hq = world
    gid = grant(hq)
    r = read(hq, "miyar", gid, session_key=None)                                                              # the key, no session
    assert (r.status_code, code(r)) == (403, "session_binding_required")
    assert code(hq.agent("miyar", f"{P}/oversight/read-grants/list", {})) == "session_binding_required"       # not even the grant list
    # another overseer's key, a task that is not an audit task, a finished audit task, an unbound audit task
    assert code(read(hq, "miyar", gid, session_key=audit_binding(hq, "haseen")[0])) == "session_not_bound"
    work = new_task(hq, tenant="alpha", assignee="miyar", title="work for the overseer")
    start(hq, work)
    wkey = bind(hq, work)
    r = read(hq, "miyar", gid, session_key=wkey)
    assert (r.status_code, code(r)) == (403, "oversight_read_needs_audit_task")
    assert code(hq.agent("miyar", f"{P}/oversight/read-grants/list", {"session_key": wkey})) == "oversight_read_needs_audit_task"
    key, tenant, task = audit_binding(hq, "miyar")
    assert ok(read(hq, "miyar", gid))["returned"] > 0                                                         # with the audit binding: reads
    bid = ok(hq.agent("miyar", f"{P}/sessions/binding", {"agent_id": "miyar", "session_key": key}, auto_session=False))["binding_id"]
    ok(hq.owner(f"{P}/sessions/unbind", {"binding_id": bid}))
    assert code(read(hq, "miyar", gid)) == "session_not_bound"                                                # unbound: nothing again
    key2 = bind(hq, {"task_id": task, "tenant_id": tenant, "assignee": "miyar"})
    assert ok(read(hq, "miyar", gid, session_key=key2))["returned"] > 0
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": tenant, "task_id": task, "to_state": "review"}))       # the audit task moves on ...
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": tenant, "task_id": task, "to_state": "done"}))        # ... and ends: the binding is dead
    assert code(read(hq, "miyar", gid, session_key=key2)) == "session_not_bound"
    # TD-A agents never get there, key or not
    tkey = session_for(hq, "mizan")
    assert code(read(hq, "mizan", gid, session_key=tkey)) == "oversight_endpoint_forbidden"


def test_the_binding_is_enforced_by_the_database_too(world, hq_db, owner_sql):
    hq = world
    gid = grant(hq)
    d = hq_db.runtime_dsn
    _, tenant, task = audit_binding(hq, "miyar")
    work = new_task(hq, tenant="alpha", assignee="miyar", title="work")
    start(hq, work)
    bind(hq, work)
    other = audit_binding(hq, "haseen")
    bad = ((None, None), ("alpha", str(uuid4())), (tenant, work["task_id"]), (other[1], other[2]))        # none / unknown / not an audit task / another agent's
    for t, k in bad:
        assert call(d, "miyar", READ_SQL, (gid, None, None, None, None, False, t, k)) == ("err", "HQ401"), (t, k)
    assert call(d, "miyar", READ_SQL, (gid, None, None, None, None, False, tenant, task))[0] == "ok"
    assert rows(owner_sql, "SELECT count(*) FROM hq.oversight_read_uses")[0][0] == 1
    # raw SQL: an overseer without an audit binding cannot even SELECT its grants or uses (RLS)
    key = audit_binding(hq, "miyar")[0]
    with as_principal(d, agent_principal("miyar")) as c:
        assert c.execute("SELECT count(*) FROM hq.oversight_read_grants").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM hq.oversight_read_uses").fetchone()[0] == 1
    bid = ok(hq.agent("miyar", f"{P}/sessions/binding", {"agent_id": "miyar", "session_key": key}, auto_session=False))["binding_id"]
    ok(hq.owner(f"{P}/sessions/unbind", {"binding_id": bid}))
    with as_principal(d, agent_principal("miyar")) as c:                                                      # only the work binding is left
        assert c.execute("SELECT count(*) FROM hq.oversight_read_grants").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM hq.oversight_read_uses").fetchone()[0] == 0
    assert call(d, "miyar", READ_SQL, (gid, None, None, None, None, False, tenant, task)) == ("err", "HQ401")


def test_every_event_of_a_read_records_the_bound_audit_task(world, owner_sql):
    hq = world
    gid = grant(hq, tenants=("alpha", "beta"))
    key, tenant, task = audit_binding(hq, "miyar")
    r = ok(read(hq, "miyar", gid))
    assert r["bound_task_id"] == task
    evs = rows(owner_sql, "SELECT tenant_id, task_id::text, detail FROM hq.audit_events WHERE action = 'oversight.read' ORDER BY seq")
    assert len(evs) == 3 and {t for _, t, _ in evs} == {task} and {d["bound_task"] for _, _, d in evs} == {task} and {d["bound_tenant"] for _, _, d in evs} == {tenant}
    assert rows(owner_sql, "SELECT task_id::text, task_tenant FROM hq.oversight_read_uses")[0] == (task, tenant)
    # a beta audit task reads a grant that covers beta (alpha + beta) ...
    bt = ok(hq.owner(f"{P}/tasks/delegate", {"tenant_id": "beta", "title": "audit beta", "assignee": "miyar", "brief": "b",
                                             "idempotency_key": "audit-beta-0001", "kind": "audit_request"}))["task"]
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": bt["task_id"], "to_state": "in_progress"}))
    bkey = bind(hq, bt)
    assert {e["tenant_id"] for e in ok(read(hq, "miyar", gid, session_key=bkey))["events"]} <= {"alpha", "beta"}
    assert rows(owner_sql, "SELECT count(*) FROM hq.audit_events WHERE action = 'oversight.read' AND task_id = %s", bt["task_id"])[0][0] == 3
    # ... but (round 4) NOT a grant that names only alpha: a live audit task of one tenant does not open the grants of others
    g2 = grant(hq, tenants=("alpha",))
    r2 = read(hq, "miyar", g2, session_key=bkey)
    assert (r2.status_code, code(r2)) == (403, "audit_task_not_in_grant_tenants")
    assert [g["grant_id"] for g in ok(hq.agent("miyar", f"{P}/oversight/read-grants/list", {"session_key": bkey}))["grants"]] == [gid]


# ═══════════════════════════ round 4 (independent review of round 3): the production dispatcher path ═══════════════════════════════
@pytest.fixture
def woken_audit(world, monkeypatch):
    """BASHT assigns an audit to miyar (POST /tasks/delegate, kind audit_request) and the DISPATCHER wakes it: the session key is the one
    the dispatcher sent to the TD-B gateway (what the overseer's host session really carries)."""
    from app.hq import dispatch

    hq = world
    sent = []
    monkeypatch.setattr(dispatch, "SENDER", lambda url, token, body: (sent.append(body) or (200, "")))
    monkeypatch.setenv("HQ_HOOKS_URL_TDB", "http://127.0.0.1:9/hooks/agent")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDB", "lab-hooks-token-tdb-0123456789abcdef")
    ok(hq.owner(f"{P}/agents/readiness", {"agent_id": "miyar", "readiness": "lab"}))
    t = ok(hq.agent("main", f"{P}/tasks/delegate", {"tenant_id": "alpha", "title": "audit alpha", "assignee": "miyar", "brief": "audit the trail",
                                                    "idempotency_key": "audit-dsp-" + uuid4().hex[:8], "kind": "audit_request"},
                    auto_session=False))["task"]
    res = {x["task_id"]: x for x in ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"]}
    assert res[t["task_id"]]["status"] == "woken", res
    key = [b for b in sent if b["agentId"] == "miyar"][-1]["sessionKey"]
    return hq, t, key


def test_knowing_the_task_id_and_the_overseer_key_is_not_enough(woken_audit, hq_db, owner_sql):
    """The round-3 dispatcher key was 'hook:hq:' + the first 20 hex of the task id: anyone holding the overseer's HMAC key and the task id
    (audit events, BASHT's own delegation reply) could present it. Now the key carries the dispatch row's random nonce."""
    hq, t, key = woken_audit
    gid = grant(hq, tenants=("alpha", "beta"))
    derived = "hook:hq:" + t["task_id"].replace("-", "")[:20]
    assert key.startswith(derived + "-") and len(key) == len(derived) + 33
    for guess in (derived, "agent:miyar:" + derived, derived + "-" + "0" * 32, key[:-1] + ("0" if key[-1] != "0" else "1")):
        r = read(hq, "miyar", gid, session_key=guess)
        assert (r.status_code, code(r)) == (404, "session_not_bound"), guess
        assert code(hq.agent("miyar", f"{P}/oversight/read-grants/list", {"session_key": guess})) == "session_not_bound"
    assert ok(read(hq, "miyar", gid, session_key=key))["bound_task_id"] == t["task_id"]                     # the woken session reads
    assert ok(read(hq, "miyar", gid, session_key="agent:miyar:" + key))["bound_task_id"] == t["task_id"]    # (also in its stored form)
    # the nonce / the woken key are not readable by the runtime role, whoever the principal (main delegated it, miyar is its assignee)
    for who in ("main", "miyar"):
        with as_principal(hq_db.runtime_dsn, agent_principal(who)) as c:
            assert c.execute("SELECT status FROM hq.task_dispatches WHERE task_id = %s", (t["task_id"],)).fetchone()[0] == "woken"
            for col in ("wake_nonce", "session_key"):
                c.execute("SAVEPOINT s")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(f"SELECT {col} FROM hq.task_dispatches WHERE task_id = %s", (t["task_id"],))
                c.execute("ROLLBACK TO s")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT hq.dispatch_session_key('alpha', %s)", (t["task_id"],))
    # the database refuses the derivable key to the dispatcher itself (it can only bind the dispatch's own key)
    from tests.hq_support import DISPATCHER
    owner_sql.execute("SELECT set_config('hq.principal', 'owner', false)")
    owner_sql.execute("UPDATE hq.task_dispatches SET status = 'pending' WHERE task_id = %s", (t["task_id"],))
    owner_sql.execute("SELECT set_config('hq.principal', '', false)")
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT * FROM hq.bind_session('miyar', %s, 'alpha', %s, 3600)", (derived, t["task_id"]))


def test_a_live_audit_task_opens_only_the_grants_of_its_tenant(world, hq_db):
    """Round 4: 'any live audit task anywhere opens every grant' is false: the bound audit task must belong to one of the grant's tenants,
    in the API, in the definer and in RLS."""
    hq = world
    _, tenant, task = audit_binding(hq, "haseen")                                                             # haseen audits from beta
    g_alpha = grant(hq, grantee="haseen", tenants=("alpha",))
    g_beta = grant(hq, grantee="haseen", tenants=("alpha", "beta"))
    r = read(hq, "haseen", g_alpha)
    assert (r.status_code, code(r)) == (403, "audit_task_not_in_grant_tenants")
    assert ok(read(hq, "haseen", g_beta))["returned"] >= 0
    listed = ok(hq.agent("haseen", f"{P}/oversight/read-grants/list", {"session_key": audit_binding(hq, "haseen")[0]}))["grants"]
    assert [g["grant_id"] for g in listed] == [g_beta]
    d = hq_db.runtime_dsn
    assert call(d, "haseen", READ_SQL, (g_alpha, None, None, None, None, False, tenant, task)) == ("err", "HQ403")
    assert call(d, "haseen", READ_SQL, (g_beta, None, None, None, None, False, tenant, task))[0] == "ok"
    with as_principal(d, agent_principal("haseen")) as c:                                                     # RLS: only the beta-covering grant
        assert [str(r[0]) for r in c.execute("SELECT grant_id FROM hq.oversight_read_grants").fetchall()] == [g_beta]
