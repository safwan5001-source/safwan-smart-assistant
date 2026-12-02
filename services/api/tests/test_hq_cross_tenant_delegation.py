"""HQ track 0016 (owner decision 2026-12-02, C): a delegation that crosses tenants needs the OWNER.

BASHT (`main`) has no session binding, so the context a delegation comes from is `parent_task_id`. A parent that belongs to ANOTHER tenant
than the one named makes the new task PROPOSED with owner_gate = 'cross_tenant' (origin tenant + task recorded, both tenants audited); only
the owner can accept it and the dispatcher does not wake it before. Same-tenant parents, owner requests and parentless (top-level)
delegations are unchanged (the last are audited as top_level and rate limited).
"""
import uuid

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, agent_principal, as_principal, code, new_task, ok, seed


@pytest.fixture
def world(hq, monkeypatch):
    from app.hq import dispatch

    seed(hq, access={("main", "alpha"): "write", ("main", "beta"): "write", ("mizan", "alpha"): "write", ("mimar", "alpha"): "write",
                     ("rawaj", "beta"): "write", ("mizan", "beta"): "write", ("miyar", "alpha"): "read", ("miyar", "beta"): "read"})
    for a in ("mizan", "rawaj", "mimar"):
        ok(hq.owner(f"{P}/agents/readiness", {"agent_id": a, "readiness": "lab"}))
    sent = []
    monkeypatch.setattr(dispatch, "SENDER", lambda url, token, body: (sent.append(body) or (200, "")))
    monkeypatch.setenv("HQ_HOOKS_URL_TDA", "http://127.0.0.1:9/hooks/agent")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDA", "lab-hooks-token-0123456789abcdef")
    hq.sent = sent
    return hq


def dlg(hq, tenant, assignee="mizan", who="main", **kw):
    body = {"tenant_id": tenant, "title": "t-" + uuid.uuid4().hex[:6], "assignee": assignee, "brief": "do the work",
            "idempotency_key": "dlg-" + uuid.uuid4().hex[:12], **kw}
    return hq.owner(f"{P}/tasks/delegate", body) if who == "owner" else hq.agent(who, f"{P}/tasks/delegate", body, auto_session=False)


def test_a_delegation_from_a_parent_of_another_tenant_waits_for_the_owner(world, owner_sql):
    hq = world
    parent = new_task(hq, tenant="alpha", assignee="mimar", title="alpha context")
    r = ok(dlg(hq, "beta", "rawaj", parent_task_id=parent["task_id"]))
    t = r["task"]
    assert r["needs_owner_acceptance"] is True and t["state"] == "proposed" and t["owner_gate"] == "cross_tenant"
    assert (t["origin_tenant_id"], t["origin_task_id"], t["tenant_id"], t["parent_task_id"]) == ("alpha", parent["task_id"], "beta", None)
    assert r["dispatch"]["status"] == "pending"
    # audited with BOTH tenants (an event in each tenant's trail) and flagged for the owner
    ev = owner_sql.execute("SELECT tenant_id, outcome, detail FROM hq.audit_events WHERE action = 'task.delegate_cross_tenant' ORDER BY seq").fetchall()
    assert [(e[0], e[1]) for e in ev] == [("beta", "proposed"), ("alpha", "proposed_outbound")]
    assert all(e[2]["origin_tenant"] == "alpha" and e[2]["target_tenant"] == "beta" and e[2]["notify_owner"] for e in ev)
    # BASHT cannot accept, queue, assign or cancel it (API and trigger); no other agent can either
    for to in ("assigned", "queued", "cancelled"):
        r2 = hq.agent("main", f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": to}, auto_session=False)
        assert (r2.status_code, code(r2)) == (403, "cross_tenant_task_needs_owner_acceptance"), to
    assert hq.agent("rawaj", f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": "in_progress"}).status_code == 403
    # nothing wakes it: the dispatcher leaves the dispatch pending, no hook is sent
    res = ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"]
    assert [(x["status"], x["reason"]) for x in res if x["task_id"] == t["task_id"]] == [("pending", "awaiting_owner_acceptance")]
    assert hq.sent == []
    # the owner accepts (assigns): the next sweep wakes it normally
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": "assigned", "assignee": "rawaj"}))
    res = {x["task_id"]: x for x in ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"]}
    assert res[t["task_id"]]["status"] == "woken" and len(hq.sent) == 1 and hq.sent[0]["agentId"] == "rawaj"


def test_the_gate_is_enforced_by_the_database(world, owner_sql, hq_db):
    hq = world
    parent = new_task(hq, tenant="alpha", assignee="mimar")
    t = ok(dlg(hq, "beta", "rawaj", parent_task_id=parent["task_id"]))["task"]
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        c.execute("SAVEPOINT s")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE hq.tasks SET state = 'assigned' WHERE task_id = %s", (t["task_id"],))
        c.execute("ROLLBACK TO s")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE hq.tasks SET assignee = 'mizan' WHERE task_id = %s", (t["task_id"],))
        c.execute("ROLLBACK TO s")
        with pytest.raises(psycopg.errors.Error):                                                         # the gate itself is immutable
            c.execute("UPDATE hq.tasks SET owner_gate = NULL WHERE task_id = %s", (t["task_id"],))
    with pytest.raises(psycopg.errors.Error):
        owner_sql.execute("UPDATE hq.tasks SET owner_gate = NULL, origin_tenant_id = NULL, origin_task_id = NULL WHERE task_id = %s", (t["task_id"],))
    with pytest.raises(psycopg.errors.CheckViolation):                                                    # an owner-gated task starts proposed
        owner_sql.execute("INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state, owner_gate, origin_tenant_id, origin_task_id)"
                          " VALUES ('beta', 'x', 'owner', 'gate-key-0001', 'assigned', 'cross_tenant', 'alpha', %s)", (parent["task_id"],))
    with pytest.raises(psycopg.errors.CheckViolation):                                                    # origin must differ from the tenant
        owner_sql.execute("INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state, owner_gate, origin_tenant_id, origin_task_id)"
                          " VALUES ('beta', 'x', 'owner', 'gate-key-0002', 'proposed', 'cross_tenant', 'beta', %s)", (parent["task_id"],))
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": "cancelled"}))     # the owner can


def test_same_tenant_owner_and_top_level_delegations_are_unchanged(world, owner_sql):
    hq = world
    parent = new_task(hq, tenant="alpha", assignee="mimar", title="alpha parent")
    same = ok(dlg(hq, "alpha", "mizan", parent_task_id=parent["task_id"]))
    assert same["needs_owner_acceptance"] is False and same["task"]["state"] == "assigned" and same["task"]["parent_task_id"] == parent["task_id"]
    assert same["task"]["owner_gate"] is None
    assert code(dlg(hq, "beta", "rawaj", who="owner", parent_task_id=parent["task_id"])) == "parent_not_found"   # the owner: as before (no gate, no link)
    owner_top = ok(dlg(hq, "beta", "rawaj", who="owner"))
    assert owner_top["task"]["state"] == "assigned" and owner_top["task"]["owner_gate"] is None
    top = ok(dlg(hq, "beta", "rawaj"))                                                                     # no parent: allowed, audited, rate limited
    assert top["task"]["state"] == "assigned" and top["needs_owner_acceptance"] is False
    ev = owner_sql.execute("SELECT detail FROM hq.audit_events WHERE action = 'task.delegate' AND tenant_id = 'beta' ORDER BY seq").fetchall()
    assert any(e[0].get("top_level") is True for e in ev) and not any(e[0].get("top_level") for e in ev[:1])
    assert owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE action = 'task.delegate_cross_tenant'").fetchone()[0] == 0
    # an unknown / unreadable parent is still a plain refusal, the same for a real task of a tenant main cannot read
    assert code(dlg(hq, "alpha", "mizan", parent_task_id=str(uuid.uuid4()))) == "parent_not_found"


def test_parentless_and_cross_tenant_delegations_are_rate_limited(world, owner_sql):
    hq = world
    owner_sql.execute("UPDATE hq.limits SET value = 3 WHERE name = 'delegations_without_parent_per_main_per_hour'")
    parent = new_task(hq, tenant="alpha", assignee="mimar")
    ok(dlg(hq, "alpha", "mizan"))
    ok(dlg(hq, "beta", "rawaj", parent_task_id=parent["task_id"]))                                          # cross-tenant counts too
    ok(dlg(hq, "alpha", "mizan"))
    r = dlg(hq, "alpha", "mizan")
    assert (r.status_code, code(r)) == (429, "delegation_rate_limited")
    ok(dlg(hq, "alpha", "mizan", parent_task_id=parent["task_id"]))                                         # a same-tenant child is not limited
    ok(dlg(hq, "alpha", "mizan", who="owner"))                                                              # nor is the owner


def test_a_replayed_cross_tenant_delegation_is_the_same_gated_task(world):
    hq = world
    parent = new_task(hq, tenant="alpha", assignee="mimar")
    body = {"tenant_id": "beta", "title": "same", "assignee": "rawaj", "brief": "b", "idempotency_key": "dlg-replay-0001", "parent_task_id": parent["task_id"]}
    a = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    b = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    assert a["task"]["task_id"] == b["task"]["task_id"] and b["created"] is False and b["task"]["owner_gate"] == "cross_tenant"
