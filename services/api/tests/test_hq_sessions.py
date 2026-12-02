"""R1.1 (lab finding E-16): task <-> session binding, so a model cannot steer a governed tool onto another tenant's task.

POST /sessions/bind is owner / control-plane only (written when the CP wakes an agent through the gateway's /hooks, with a
`hook:hq:` session key it chose); POST /sessions/binding is the gateway lookup by (agent_id, session_key), in the shape the engine's
client (broker/hq/lib/hq-cp-client.mjs getSessionBinding) expects."""
import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, agent_principal, as_principal, code, new_task, ok, seed


def _bind(hq, task, agent="mizan", key="hook:hq:wake-1", tenant="alpha", **extra):
    return hq.owner(f"{P}/sessions/bind", {"agent_id": agent, "session_key": key, "tenant_id": tenant, "task_id": task["task_id"],
                                           **extra})


def _lookup(hq, agent="mizan", key="hook:hq:wake-1", as_agent=None, gw=None):
    return hq.agent(as_agent or agent, f"{P}/sessions/binding", {"agent_id": agent, "session_key": key}, gw=gw)


def test_bind_then_lookup_in_the_engine_client_shape(hq):
    seed(hq)
    t = new_task(hq)
    b = ok(_bind(hq, t, ttl_seconds=600))
    assert b["created"] is True and b["binding"]["gateway"] == "TD-A" and b["binding"]["bound_by"].startswith("owner:")
    again = ok(_bind(hq, t))
    assert again["created"] is False and again["binding"]["binding_id"] == b["binding"]["binding_id"]  # idempotent re-wake
    for key in ("hook:hq:wake-1", "agent:mizan:hook:hq:wake-1"):  # logical hook key and the agent-scoped stored form
        r = ok(_lookup(hq, key=key))
        assert {k: r[k] for k in ("agent_id", "session_key", "tenant_id", "task_id")} == \
            {"agent_id": "mizan", "session_key": key, "tenant_id": "alpha", "task_id": t["task_id"]}
        assert r["bound_at"] < r["expires_at"]
    r = _lookup(hq, key="agent:mizan:main")
    assert r.status_code == 404 and code(r) == "session_not_bound"


def test_only_the_owner_binds_and_keys_must_be_hook_hq(hq):
    seed(hq)
    t = new_task(hq)
    for agent in ("main", "mizan", "miyar"):
        r = hq.agent(agent, f"{P}/sessions/bind", {"agent_id": "mizan", "session_key": "hook:hq:x1", "tenant_id": "alpha",
                                                   "task_id": t["task_id"]})
        assert r.status_code == 403 and code(r) == "owner_only", agent
    for key in ("agent:mizan:main", "hook:gmail:1", "hook:hq:", "agent:rawaj:hook:hq:x1", "HOOK:HQ:x1"):
        assert code(_bind(hq, t, key=key)) == "session_key_not_hook_hq", key
    assert _bind(hq, t, ttl_seconds=10).status_code == 422 and _bind(hq, t, ttl_seconds=86401).status_code == 422
    assert code(_bind(hq, t, gateway="TD-B")) == "gateway_mismatch"
    assert code(_bind(hq, t, agent="masar")) == "agent_has_no_gateway"


def test_one_live_binding_per_session_and_only_for_the_assignee(hq):
    seed(hq)
    t1, t2 = new_task(hq), new_task(hq)
    ok(_bind(hq, t1))
    r = _bind(hq, t2)
    assert r.status_code == 409 and code(r) == "session_already_bound"
    other = new_task(hq, assignee="mimar")
    assert code(_bind(hq, other, key="hook:hq:wake-2")) == "task_not_assigned_to_agent"
    ok(_bind(hq, t2, key="hook:hq:wake-2"))  # another session of the same agent is fine


def test_cross_tenant_binding_is_refused_and_revoked_access_unbinds(hq):
    seed(hq)
    beta_task = new_task(hq, tenant="beta", assignee="mizan")  # the owner can assign it, but mizan has no access to beta
    r = _bind(hq, beta_task, tenant="beta")
    assert r.status_code == 403 and code(r) == "tenant_forbidden"
    # a task id from alpha cannot be bound under beta (ids are per tenant)
    alpha_task = new_task(hq)
    assert code(hq.owner(f"{P}/sessions/bind", {"agent_id": "mizan", "session_key": "hook:hq:z1", "tenant_id": "beta",
                                                "task_id": alpha_task["task_id"]})) == "task_not_found"
    ok(_bind(hq, alpha_task))
    assert ok(_lookup(hq))["tenant_id"] == "alpha"
    ok(hq.owner(f"{P}/tenants/access", {"agent_id": "mizan", "tenant_id": "alpha", "access": None}))
    assert code(_lookup(hq)) == "session_not_bound"  # fail closed once the tenant access is gone


def test_agents_read_only_their_own_bindings_and_gateways_never_cross(hq, hq_db):
    seed(hq)
    t = new_task(hq)
    ok(_bind(hq, t))
    r = _lookup(hq, as_agent="mimar")                         # same gateway, another agent
    assert r.status_code == 403 and code(r) == "binding_of_another_agent"
    review = new_task(hq, assignee="haseen", title="Security review")
    ok(_bind(hq, review, agent="haseen", key="hook:hq:review-1"))
    assert ok(_lookup(hq, agent="haseen", key="hook:hq:review-1"))["task_id"] == review["task_id"]
    assert code(_lookup(hq, agent="haseen", key="hook:hq:review-1", as_agent="main")) == "binding_of_another_agent"
    assert code(_lookup(hq, agent="haseen", key="hook:hq:review-1", gw="TD-A")) == "agent_not_in_gateway_domain"
    assert code(_lookup(hq, agent="mizan", key="hook:hq:wake-1", as_agent="miyar")) == "binding_of_another_agent"
    # database level: each principal sees only its own bindings through its own gateway, even with forged settings
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
        assert conn.execute("SELECT agent_id FROM hq.session_bindings").fetchall() == [("mizan",)]
    with as_principal(hq_db.runtime_dsn, agent_principal("haseen")) as conn:
        assert conn.execute("SELECT agent_id FROM hq.session_bindings").fetchall() == [("haseen",)]
    with psycopg.connect(hq_db.runtime_dsn, autocommit=True) as conn, conn.transaction():
        conn.execute("SELECT set_config('hq.principal', 'agent', true), set_config('hq.agent_id', 'haseen', true),"
                     " set_config('hq.gateway', 'TD-A', true)")
        assert conn.execute("SELECT count(*) FROM hq.session_bindings").fetchone()[0] == 0


def test_expiry_finished_task_unbind_and_rebind(hq, owner_sql):
    seed(hq)
    t1, t2 = new_task(hq), new_task(hq)
    b = ok(_bind(hq, t1))["binding"]
    owner_sql.execute("ALTER TABLE hq.session_bindings DISABLE TRIGGER session_bindings_guard")
    owner_sql.execute("UPDATE hq.session_bindings SET bound_at = now() - interval '2 hours', expires_at = now() - interval '1 hour'"
                      " WHERE binding_id = %s", (b["binding_id"],))
    owner_sql.execute("ALTER TABLE hq.session_bindings ENABLE TRIGGER session_bindings_guard")
    assert code(_lookup(hq)) == "session_not_bound"
    b2 = ok(_bind(hq, t2))["binding"]                       # the expired row is superseded, the session can be re-bound
    assert ok(_lookup(hq))["task_id"] == t2["task_id"]
    for s in ("in_progress", "done"):
        ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t2["task_id"], "to_state": s}))
    assert code(_lookup(hq)) == "session_not_bound"         # a finished task binds nothing
    assert hq.agent("main", f"{P}/sessions/unbind", {"binding_id": b2["binding_id"]}).status_code == 403
    ok(hq.owner(f"{P}/sessions/unbind", {"binding_id": b2["binding_id"]}))
    assert code(hq.owner(f"{P}/sessions/unbind", {"binding_id": b2["binding_id"]})) == "binding_not_live"


def test_bindings_are_immutable_and_written_only_by_the_function(hq, hq_db, owner_sql):
    seed(hq)
    t1, t2 = new_task(hq), new_task(hq)
    b = ok(_bind(hq, t1))["binding"]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("UPDATE hq.session_bindings SET task_id = %s WHERE binding_id = %s", (t2["task_id"], b["binding_id"]))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("DELETE FROM hq.session_bindings")
    for principal in (agent_principal("main"), agent_principal("mizan")):
        with as_principal(hq_db.runtime_dsn, principal) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO hq.session_bindings (tenant_id, task_id, agent_id, gateway, session_key, bound_by, expires_at)"
                             " VALUES ('alpha', %s, 'mizan', 'TD-A', 'hook:hq:forged', 'owner:x', now() + interval '1 hour')",
                             (t2["task_id"],))
        with as_principal(hq_db.runtime_dsn, principal) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the bind function checks the principal itself
                conn.execute("SELECT * FROM hq.bind_session('mizan', 'hook:hq:forged', 'alpha', %s, 600)", (t2["task_id"],))
    n = owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE action = 'session.bind'").fetchone()[0]
    assert n == 1
