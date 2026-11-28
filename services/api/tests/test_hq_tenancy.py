"""Owner review point 5: tenant isolation. Two tenants hold objects with IDENTICAL ids, titles and idempotency keys; an agent with
access to one of them reads ZERO rows of the other - through the API (explicit SQL predicate) and in raw SQL (RLS alone)."""
from uuid import UUID

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from app.hq import store
from tests.hq_support import DIGEST_A, OWNER, P, agent_principal, as_principal, bind, code, new_task, ok, seed, session_for

SAME_ID = UUID("44444444-4444-4444-8444-444444444444")
SAME_TITLE = "Payroll reconciliation"
SAME_KEY = "same-key-0001"


@pytest.fixture
def twins(hq, owner_sql):
    seed(hq)
    for tenant in ("alpha", "beta"):  # the same task id, title and key in both tenants (possible: keys are (tenant_id, id))
        owner_sql.execute("INSERT INTO hq.tasks (tenant_id, task_id, title, assignee, created_by, idempotency_key, state)"
                          " VALUES (%s, %s, %s, %s, 'owner', %s, 'assigned')",
                          (tenant, SAME_ID, SAME_TITLE, "mizan" if tenant == "alpha" else "rawaj", SAME_KEY))
        owner_sql.execute("INSERT INTO hq.task_events (tenant_id, task_id, actor, kind) VALUES (%s, %s, 'owner', 'created')",
                          (tenant, SAME_ID))
        owner_sql.execute("INSERT INTO hq.knowledge_records (record_id, scope_kind, tenant_id, domain, title, body, source, confidence,"
                          " sensitivity, status, proposed_by, approved_by) VALUES (%s, 'tenant', %s, 'finance', %s, %s, 'test', 'high',"
                          " 'confidential', 'approved', 'owner', 'owner:x')", (SAME_ID, tenant, SAME_TITLE, f"secret of {tenant}"))
    owner_sql.execute("INSERT INTO hq.knowledge_records (record_id, scope_kind, tenant_id, domain, title, body, source, confidence,"
                      " sensitivity, status, proposed_by, approved_by) VALUES (%s, 'global', NULL, 'finance', %s, 'IFRS 15 method',"
                      " 'IFRS', 'high', 'public', 'approved', 'owner', 'owner:x')", (SAME_ID, SAME_TITLE))
    owner_sql.execute("INSERT INTO hq.usage_samples (tenant_id, agent_id, cost_usd, recorded_by) VALUES ('beta', 'rawaj', 1, 'owner')")
    return hq


def _twin(tenant: str) -> dict:
    return {"tenant_id": tenant, "task_id": str(SAME_ID), "assignee": "mizan" if tenant == "alpha" else "rawaj"}


def test_api_reads_never_cross_tenants(twins, hq_db):
    hq = twins
    # mizan: alpha only, and (R1.2) only from inside its bound session
    mk = bind(hq, _twin("alpha"))
    tasks = ok(hq.agent("mizan", f"{P}/tasks/list", {"session_key": mk}))["tasks"]
    assert [(t["tenant_id"], t["task_id"]) for t in tasks] == [("alpha", str(SAME_ID))]
    assert ok(hq.agent("mizan", f"{P}/tasks/list", {"session_key": mk, "title": SAME_TITLE}))["tasks"][0]["tenant_id"] == "alpha"
    assert code(hq.agent("mizan", f"{P}/tasks/list", {"session_key": mk, "tenant_id": "beta"})) == "tenant_not_bound"
    assert code(hq.agent("mizan", f"{P}/tasks/list", {}, auto_session=False)) == "session_binding_required"
    r = hq.agent("mizan", f"{P}/tasks/get", {"session_key": mk, "tenant_id": "beta", "task_id": str(SAME_ID)})
    assert r.status_code == 409 and code(r) == "tenant_not_bound"
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:   # below the API: same id, other tenant = not found
        with pytest.raises(store.HQError) as e:
            store.get_task(conn, agent_principal("mizan"), "beta", SAME_ID)
    assert e.value.status == 404
    assert ok(hq.agent("mizan", f"{P}/tasks/get", {"session_key": mk}))["assignee"] == "mizan"
    assert [t["tenant_id"] for t in ok(hq.agent("mizan", f"{P}/tenants", method="GET"))["tenants"]] == ["alpha"]
    # rawaj: beta only
    rk = bind(hq, _twin("beta"))
    assert [t["tenant_id"] for t in ok(hq.agent("rawaj", f"{P}/tasks/list", {"session_key": rk}))["tasks"]] == ["beta"]
    # the owner sees both
    assert sorted(t["tenant_id"] for t in ok(hq.owner(f"{P}/tasks/list", {"title": SAME_TITLE}))["tasks"]) == ["alpha", "beta"]


def test_knowledge_search_returns_own_tenant_and_global_only(twins):
    hq = twins
    mk = bind(hq, _twin("alpha"))
    recs = ok(hq.agent("mizan", f"{P}/knowledge/search", {"query": "Payroll", "session_key": mk}))["records"]
    assert sorted((r["scope_kind"], r["tenant_id"]) for r in recs) == [("global", None), ("tenant", "alpha")]
    assert all("beta" not in r["body"] for r in recs)
    assert code(hq.agent("mizan", f"{P}/knowledge/search", {"query": "secret", "tenant_id": "beta", "session_key": mk})) \
        == "tenant_not_bound"
    assert hq.agent("mizan", f"{P}/knowledge/search", {"query": "secret", "tenant_id": "beta"}).status_code == 403
    assert ok(hq.agent("mizan", f"{P}/knowledge/search", {"query": "secret of beta", "session_key": mk}))["records"] == []


def test_same_idempotency_key_in_two_tenants_creates_two_tasks_not_a_leak(hq):
    seed(hq)
    a = ok(hq.owner(f"{P}/tasks", {"tenant_id": "alpha", "title": "T", "idempotency_key": "shared-key-01", "assignee": "mizan"}))
    b = ok(hq.agent("main", f"{P}/tasks", {"tenant_id": "beta", "title": "T", "idempotency_key": "shared-key-01", "assignee": "rawaj"}))
    assert a["created"] and b["created"] and a["task"]["task_id"] != b["task"]["task_id"]
    # rawaj re-sending alpha's key in beta gets beta's task, never alpha's
    again = ok(hq.agent("main", f"{P}/tasks", {"tenant_id": "beta", "title": "T", "idempotency_key": "shared-key-01", "assignee": "rawaj"}))
    assert again["task"]["tenant_id"] == "beta" and again["task"]["task_id"] == b["task"]["task_id"]


def test_rls_alone_hides_other_tenants_in_raw_sql(twins, hq_db):
    """No WHERE clause at all: the policies are the only filter."""
    tables = ("hq.tasks", "hq.task_events", "hq.knowledge_records", "hq.tenants", "hq.usage_samples", "hq.agent_tenant_access")
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
        seen = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}
        assert conn.execute("SELECT count(*) FROM hq.tasks WHERE tenant_id = 'beta'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM hq.knowledge_records WHERE tenant_id = 'beta'").fetchone()[0] == 0
        assert conn.execute("SELECT DISTINCT tenant_id FROM hq.tasks").fetchall() == [("alpha",)]
    assert seen == {"hq.tasks": 1, "hq.task_events": 1, "hq.knowledge_records": 2, "hq.tenants": 1, "hq.usage_samples": 0,
                    "hq.agent_tenant_access": 1}
    with as_principal(hq_db.runtime_dsn, OWNER) as conn:
        assert conn.execute("SELECT count(*) FROM hq.tasks").fetchone()[0] == 2
    # without any principal the runtime role sees nothing at all
    with psycopg.connect(hq_db.runtime_dsn, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM hq.tasks").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM hq.tenants").fetchone()[0] == 0


def test_writes_into_another_tenant_are_refused_by_rls(twins, hq_db):
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state)"
                         " VALUES ('beta', 'x', 'agent:mizan', 'inject-0001', 'proposed')")
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
        assert conn.execute("UPDATE hq.tasks SET state = 'cancelled' WHERE tenant_id = 'beta'").rowcount == 0


def test_cross_tenant_references_are_impossible_by_construction(twins, owner_sql):
    """Every reference carries tenant_id: a row of beta cannot point at a task that exists only in alpha - even as the owner."""
    alpha_only = new_task(twins, tenant="alpha")["task_id"]
    refs = [
        "INSERT INTO hq.approvals (tenant_id, task_id, agent_id, action, payload_digest, summary, expires_at)"
        " VALUES ('beta', %(t)s, 'rawaj', 'x.y', %(d)s, '{}', now() + interval '5 minutes')",
        "INSERT INTO hq.effects (tenant_id, idempotency_key, agent_id, task_id, step, action_class, payload_digest) VALUES ('beta',"
        " encode(sha256(convert_to('rawaj|' || %(t)s || '|s|' || %(d)s, 'UTF8')), 'hex'), 'rawaj', %(t)s::uuid, 's', 's', %(d)s)",
        "INSERT INTO hq.task_events (tenant_id, task_id, actor, kind) VALUES ('beta', %(t)s, 'owner', 'x.y')",
        "INSERT INTO hq.usage_samples (tenant_id, agent_id, task_id, cost_usd, recorded_by) VALUES ('beta', 'rawaj', %(t)s, 1, 'owner')",
        "INSERT INTO hq.tasks (tenant_id, title, created_by, parent_task_id, idempotency_key, state)"
        " VALUES ('beta', 'child', 'owner', %(t)s, 'child-of-alpha', 'queued')",
    ]
    for sql in refs:
        with pytest.raises((psycopg.errors.ForeignKeyViolation,)):
            owner_sql.execute(sql, {"t": str(alpha_only), "d": DIGEST_A})


def test_knowledge_scope_check(owner_sql, hq):
    seed(hq)
    base = ("INSERT INTO hq.knowledge_records (scope_kind, tenant_id, domain, title, body, source, confidence, sensitivity,"
            " proposed_by) VALUES (%s, %s, 'finance', 't', 'b', 's', 'low', 'internal', 'owner')")
    for scope, tenant in (("global", "alpha"), ("tenant", None), ("company", "alpha")):
        with pytest.raises(psycopg.errors.CheckViolation):
            owner_sql.execute(base, (scope, tenant))


def test_agents_propose_into_their_tenant_only_and_owner_approves(hq):
    seed(hq)
    body = {"scope_kind": "tenant", "tenant_id": "alpha", "domain": "finance", "title": "Alpha VAT calendar", "body": "Quarterly",
            "source": "ZATCA", "confidence": "high", "sensitivity": "internal"}
    mk = session_for(hq, "mizan")
    rec = ok(hq.agent("mizan", f"{P}/knowledge/propose", {**body, "session_key": mk}))
    assert rec["status"] == "proposed" and rec["tenant_id"] == "alpha"
    assert code(hq.agent("mizan", f"{P}/knowledge/propose", {**body, "tenant_id": "beta", "session_key": mk})) == "tenant_not_bound"
    search = lambda a, t="alpha": hq.agent(a, f"{P}/knowledge/search", {"query": "VAT calendar",  # noqa: E731
                                                                        "session_key": session_for(hq, a, t)})
    assert ok(search("mimar"))["records"] == []  # not yet approved
    assert hq.agent("main", f"{P}/knowledge/approve", {"pk": rec["pk"]}).status_code == 403
    ok(hq.owner(f"{P}/knowledge/approve", {"pk": rec["pk"]}))
    assert len(ok(search("mimar"))["records"]) == 1
    assert ok(search("rawaj", "beta"))["records"] == []


def test_effects_and_approvals_of_another_tenant_are_invisible(hq, owner_sql):
    seed(hq)
    t = new_task(hq, tenant="beta", assignee="rawaj")
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": "in_progress"}))
    eff = ok(hq.agent("rawaj", f"{P}/effects/reserve", {"tenant_id": "beta", "task_id": t["task_id"], "step": "ads.publish",
                                                       "payload_digest": DIGEST_A}))["effect"]
    mk = session_for(hq, "mizan")
    assert code(hq.agent("mizan", f"{P}/effects/get", {"tenant_id": "beta", "effect_id": eff["effect_id"]})) \
        == "session_binding_required"
    assert code(hq.agent("mizan", f"{P}/effects/get", {"session_key": mk, "tenant_id": "beta", "effect_id": eff["effect_id"]})) \
        == "tenant_not_bound"
    assert hq.agent("mizan", f"{P}/effects/get", {"session_key": mk, "effect_id": eff["effect_id"]}).status_code == 404
    assert code(hq.agent("mizan", f"{P}/effects/reserve", {"tenant_id": "beta", "task_id": t["task_id"], "step": "ads.publish",
                                                          "payload_digest": DIGEST_A})) == "session_binding_required"
    r = ok(hq.owner(f"{P}/preflight", {"agent_id": "mizan", "tenant_id": "beta"}))
    assert "tenant_forbidden" in r["reasons"]
