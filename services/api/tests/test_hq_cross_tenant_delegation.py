"""HQ track 0016 (owner decision 2026-12-02, C): a delegation that crosses tenants needs the OWNER.

BASHT (`main`) has no session binding, so the context a delegation comes from is `parent_task_id`. A parent that belongs to ANOTHER tenant
than the one named makes the new task PROPOSED with owner_gate = 'cross_tenant' (origin tenant + task recorded, both tenants audited); only
the owner can accept it and the dispatcher does not wake it before. Same-tenant parents, owner requests and parentless (top-level)
delegations are unchanged (the last are audited as top_level). Round 4: EVERY task main creates (POST /tasks) or delegates counts against
one hourly limit; a cross-tenant audit request is refused explicitly; the dispatcher neither looks at nor binds a proposed task, and a
binding to a proposed task is not live.
"""
import uuid

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import DISPATCHER, P, agent_principal, as_principal, bind, code, new_task, ok, seed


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
    assert (r["dispatch"]["status"], r["dispatch"]["reason"]) == ("pending", "awaiting_owner_acceptance")
    # audited with BOTH tenants (an event in each tenant's trail) and flagged for the owner
    ev = owner_sql.execute("SELECT tenant_id, outcome, detail FROM hq.audit_events WHERE action = 'task.delegate_cross_tenant' ORDER BY seq").fetchall()
    assert [(e[0], e[1]) for e in ev] == [("beta", "proposed"), ("alpha", "proposed_outbound")]
    assert all(e[2]["origin_tenant"] == "alpha" and e[2]["target_tenant"] == "beta" and e[2]["notify_owner"] for e in ev)
    # BASHT cannot accept, queue, assign or cancel it (API and trigger); no other agent can either
    for to in ("assigned", "queued", "cancelled"):
        r2 = hq.agent("main", f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": to}, auto_session=False)
        assert (r2.status_code, code(r2)) == (403, "cross_tenant_task_needs_owner_acceptance"), to
    # the assignee: a session bound to a still-`proposed` task is not a live binding (round 4), so it does not even reach the task
    r3 = hq.agent("rawaj", f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": "in_progress"})
    assert (r3.status_code, code(r3)) == (404, "session_not_bound")
    # nothing wakes it: the sweep does not even look at it (round 4: no re-marking), the dispatch stays pending, no hook is sent
    res = ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"]
    assert [x for x in res if x["task_id"] == t["task_id"]] == []
    assert owner_sql.execute("SELECT status, reason FROM hq.task_dispatches WHERE task_id = %s", (t["task_id"],)).fetchone() == \
        ("pending", "awaiting_owner_acceptance")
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


def test_every_task_main_creates_or_delegates_is_rate_limited(world, owner_sql):
    """Round 4 (C): one counter for every task main creates (POST /tasks) or delegates, in any tenant, with or without a parent."""
    hq = world
    owner_sql.execute("UPDATE hq.limits SET value = 4 WHERE name = 'main_task_creations_per_hour'")
    parent = new_task(hq, tenant="alpha", assignee="mimar")                                                 # the owner's: not counted
    ok(dlg(hq, "alpha", "mizan"))                                                                           # parentless
    ok(dlg(hq, "beta", "rawaj", parent_task_id=parent["task_id"]))                                          # cross-tenant
    ok(dlg(hq, "alpha", "mizan", parent_task_id=parent["task_id"]))                                         # a same-tenant child counts too
    ok(hq.agent("main", f"{P}/tasks", {"tenant_id": "beta", "title": "plain", "idempotency_key": "plain-" + uuid.uuid4().hex[:8],
                                       "assignee": "rawaj"}, auto_session=False))                         # and so does POST /tasks
    for r in (dlg(hq, "alpha", "mizan"), dlg(hq, "alpha", "mizan", parent_task_id=parent["task_id"]),
              hq.agent("main", f"{P}/tasks", {"tenant_id": "alpha", "title": "x", "idempotency_key": "plain-" + uuid.uuid4().hex[:8]},
                       auto_session=False)):
        assert (r.status_code, code(r)) == (429, "delegation_rate_limited")
    ok(dlg(hq, "alpha", "mizan", who="owner"))                                                              # the owner is not limited
    assert owner_sql.execute("SELECT count(*) FROM hq.tasks WHERE created_by = 'agent:main'").fetchone()[0] == 4


def test_an_anchor_task_does_not_avoid_the_limit(world, owner_sql):
    """Reviewer probe: main creates an `assigned` anchor in the target tenant with POST /tasks, then delegates under it as a same-tenant
    parent (neither gated nor, before round 4, counted). Now the anchor and every delegation under it count."""
    hq = world
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'main_task_creations_per_hour'")
    ok(dlg(hq, "beta", "rawaj"))
    anchor = ok(hq.agent("main", f"{P}/tasks", {"tenant_id": "beta", "title": "anchor", "idempotency_key": "anc-" + uuid.uuid4().hex[:8],
                                               "assignee": "rawaj"}, auto_session=False))["task"]
    assert anchor["state"] == "assigned"
    r = dlg(hq, "beta", "rawaj", parent_task_id=anchor["task_id"])
    assert (r.status_code, code(r)) == (429, "delegation_rate_limited")


def test_an_exact_replay_at_the_limit_returns_the_existing_task(world, owner_sql):
    hq = world
    owner_sql.execute("UPDATE hq.limits SET value = 1 WHERE name = 'main_task_creations_per_hour'")
    body = {"tenant_id": "alpha", "title": "once", "assignee": "mizan", "brief": "b", "idempotency_key": "dlg-at-limit-01"}
    a = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    b = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))                               # at the limit: still the replay
    assert b["created"] is False and b["task"]["task_id"] == a["task"]["task_id"]
    tb = {"tenant_id": "alpha", "title": "plain", "idempotency_key": "task-at-limit-1"}
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'main_task_creations_per_hour'")
    t1 = ok(hq.agent("main", f"{P}/tasks", tb, auto_session=False))
    t2 = ok(hq.agent("main", f"{P}/tasks", tb, auto_session=False))
    assert t2["created"] is False and t2["task"]["task_id"] == t1["task"]["task_id"]
    r = dlg(hq, "alpha", "mizan")                                                                           # a NEW key is refused
    assert (r.status_code, code(r)) == (429, "delegation_rate_limited")


def test_a_cross_tenant_audit_request_is_refused_explicitly(world, owner_sql):
    hq = world
    parent = new_task(hq, tenant="alpha", assignee="mimar")
    r = dlg(hq, "beta", "miyar", parent_task_id=parent["task_id"], kind="audit_request")
    assert (r.status_code, code(r)) == (422, "cross_tenant_audit_request_not_allowed")
    assert owner_sql.execute("SELECT count(*) FROM hq.tasks WHERE tenant_id = 'beta' AND kind = 'audit_request'").fetchone()[0] == 0
    ok(dlg(hq, "beta", "miyar", kind="audit_request"))                                                      # parentless: as before


def test_a_proposed_task_is_never_bound_by_the_dispatcher_nor_live(world, owner_sql, hq_db):
    """Round 4 (C backstop in SQL): the dispatcher cannot bind a gated task even with its own key; an owner binding to a proposed task is
    not a live binding for has_live_binding / lock_live_binding / task_scope_visible."""
    hq = world
    parent = new_task(hq, tenant="alpha", assignee="mimar")
    t = ok(dlg(hq, "beta", "rawaj", parent_task_id=parent["task_id"]))["task"]
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        key = c.execute("SELECT hq.dispatch_session_key('beta', %s)", (t["task_id"],)).fetchone()[0]
        c.execute("SAVEPOINT s")
        for k in (key, "hook:hq:" + t["task_id"].replace("-", "")[:20]):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("SELECT * FROM hq.bind_session('rawaj', %s, 'beta', %s, 3600)", (k, t["task_id"]))
            c.execute("ROLLBACK TO s")
    okey = bind(hq, t)                                                                                      # the owner may bind it ...
    with as_principal(hq_db.runtime_dsn, agent_principal("rawaj")) as c:                                    # ... but it is not live
        assert c.execute("SELECT hq.has_live_binding('beta', %s), hq.lock_live_binding('beta', %s), hq.task_scope_visible('beta', %s)",
                         (t["task_id"], t["task_id"], t["task_id"])).fetchone() == (False, False, False)
    assert code(hq.agent("rawaj", f"{P}/notes/put", {"session_key": okey, "title": "x", "content": "y",
                                                     "idempotency_key": "note-prop-0001"}, auto_session=False)) == "session_not_bound"
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": "assigned", "assignee": "rawaj"}))
    with as_principal(hq_db.runtime_dsn, agent_principal("rawaj")) as c:                                    # accepted: live
        assert c.execute("SELECT hq.has_live_binding('beta', %s)", (t["task_id"],)).fetchone()[0] is True


def test_gated_dispatches_do_not_starve_the_sweep_and_are_picked_up_after_acceptance(world, owner_sql):
    hq = world
    parent = new_task(hq, tenant="alpha", assignee="mimar")
    gated = [ok(dlg(hq, "beta", "rawaj", parent_task_id=parent["task_id"]))["task"] for _ in range(4)]
    before = owner_sql.execute("SELECT max(updated_at) FROM hq.task_dispatches").fetchone()[0]
    normal = ok(dlg(hq, "alpha", "mizan"))["task"]
    res = ok(hq.owner(f"{P}/tasks/dispatch", {"limit": 2}))["results"]                                     # a batch smaller than the gated backlog
    assert [(x["task_id"], x["status"]) for x in res] == [(normal["task_id"], "woken")]                    # the gated rows are not even touched
    assert owner_sql.execute("SELECT max(updated_at) FROM hq.task_dispatches WHERE task_id = ANY(%s::uuid[])",
                             ([g["task_id"] for g in gated],)).fetchone()[0] <= before
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": gated[1]["task_id"], "to_state": "assigned", "assignee": "rawaj"}))
    res = ok(hq.owner(f"{P}/tasks/dispatch", {"limit": 2}))["results"]
    assert [(x["task_id"], x["status"]) for x in res] == [(gated[1]["task_id"], "woken")]
    assert hq.sent[-1]["agentId"] == "rawaj"


def test_a_replayed_cross_tenant_delegation_is_the_same_gated_task(world):
    hq = world
    parent = new_task(hq, tenant="alpha", assignee="mimar")
    body = {"tenant_id": "beta", "title": "same", "assignee": "rawaj", "brief": "b", "idempotency_key": "dlg-replay-0001", "parent_task_id": parent["task_id"]}
    a = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    b = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    assert a["task"]["task_id"] == b["task"]["task_id"] and b["created"] is False and b["task"]["owner_gate"] == "cross_tenant"
