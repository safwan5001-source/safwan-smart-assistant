"""HQ control plane core: registry, tasks + state machine + delegation depth, grants, approvals (verify_and_consume), kill switch,
session-key convention."""
import threading

import psycopg
import pytest

from app.hq import session_keys, store
from tests.hq_support import *  # noqa: F403
from tests.hq_support import (DIGEST_A, DIGEST_B, P, agent_principal, as_principal, code, grant, new_task, ok, seed, session_for,
                              start)


# ── registry ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_registry_has_the_15_roles_with_trust_domains(hq):
    agents = {a["agent_id"]: a for a in ok(hq.owner(f"{P}/agents", method="GET"))["agents"]}
    assert len(agents) == 15
    assert {a for a, v in agents.items() if v["trust_domain"] == "TD-B"} == {"miyar", "haseen"}
    assert {a for a, v in agents.items() if v["trust_domain"] == "TD-A"} == {"main", "mizan", "mimar", "rawaj", "ibdaa"}
    assert agents["main"]["readiness"] == "active" and agents["mizan"]["readiness"] == "target"
    assert all(v["readiness"] in {"target", "lab", "restricted", "active", "paused", "degraded"} for v in agents.values())


def test_registry_constraints_pin_the_overseers_to_td_b(owner_sql):
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql.execute("UPDATE hq.agents SET trust_domain = 'TD-A' WHERE agent_id = 'miyar'")
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql.execute("UPDATE hq.agents SET trust_domain = 'TD-B' WHERE agent_id = 'main'")
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql.execute("UPDATE hq.agents SET readiness = 'sleeping' WHERE agent_id = 'main'")


def test_only_the_owner_changes_readiness(hq):
    assert code(hq.agent("main", f"{P}/agents/readiness", {"agent_id": "mizan", "readiness": "active"})) == "owner_only"
    assert ok(hq.owner(f"{P}/agents/readiness", {"agent_id": "mizan", "readiness": "paused"}))["readiness"] == "paused"


# ── tasks ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_task_create_is_idempotent_per_key(hq):
    seed(hq)
    body = {"tenant_id": "alpha", "title": "Close the month", "idempotency_key": "close-2026-11", "assignee": "mizan"}
    first = ok(hq.owner(f"{P}/tasks", body))
    again = ok(hq.owner(f"{P}/tasks", body))
    assert first["created"] is True and again["created"] is False
    assert first["task"]["task_id"] == again["task"]["task_id"] and first["task"]["state"] == "assigned"
    changed = hq.owner(f"{P}/tasks", {**body, "title": "Something else"})
    assert changed.status_code == 409 and code(changed) == "idempotency_key_reused_with_different_request"
    assert len(ok(hq.owner(f"{P}/tasks/list", {"tenant_id": "alpha"}))["tasks"]) == 1


@pytest.fixture
def caps_enforced(hq_db):
    """These tests exercise grant mechanics on `broker__daftra_propose*`, a grant-vocabulary operation. Since round 4 (migrations_hq/0017)
    such an operation is grantable only while its caps are enforced (shipped: false), so they simulate that day, like test_hq_cp_tools.py."""
    with psycopg.connect(hq_db.owner_dsn, autocommit=True) as c:
        c.execute("UPDATE hq.grantable_operations SET caps_enforced = true")


def test_tasks_from_non_coordinators_are_proposed_and_only_owner_or_main_accept(hq):
    seed(hq)
    session_for(hq, "mizan")           # mizan proposes from inside a bound session (R1.2); the proposal lands in the bound tenant
    t = new_task(hq, assignee="mimar", by="mizan")
    assert t["state"] == "proposed" and t["created_by"] == "agent:mizan"
    r = hq.agent("mimar", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "assigned"})
    assert (r.status_code, code(r)) == (404, "session_not_bound")      # round 4: a binding to a still-proposed task is not live
    moved = ok(hq.agent("main", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "assigned"}))
    assert moved["state"] == "assigned"
    assert new_task(hq, assignee="mizan", by="main")["state"] == "assigned"


def test_state_machine_rejects_illegal_transitions(hq):
    seed(hq)
    t = new_task(hq)
    r = hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "done"})
    assert r.status_code == 409 and code(r) == "illegal_transition"
    for s in ("in_progress", "review", "done"):
        ok(hq.agent("mizan", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": s}))
    r = hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "in_progress"})
    assert code(r) == "illegal_transition"  # done is terminal


def test_only_the_assignee_moves_its_task_and_overseers_never_do(hq):
    seed(hq)
    t = new_task(hq, assignee="mizan")
    # R1.2: a non-assignee can never hold a binding to the task (the CP binds only the assignee), so it never gets that far
    assert code(hq.agent("mimar", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "in_progress"})) \
        == "session_binding_required"
    mimar_key = session_for(hq, "mimar")
    assert code(hq.agent("mimar", f"{P}/tasks/transition", {"session_key": mimar_key, "task_id": t["task_id"],
                                                             "to_state": "in_progress"})) == "task_not_bound"
    assert code(hq.agent("miyar", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "cancelled"})) \
        in {"tenant_forbidden", "oversight_has_no_execution_powers", "session_binding_required"}


def test_delegation_depth_is_derived_and_capped_at_two(hq, owner_sql):
    seed(hq)
    root = new_task(hq, assignee="mizan")
    child = new_task(hq, assignee="mimar", parent=root["task_id"], by="main")
    assert root["delegation_depth"] == 1 and child["delegation_depth"] == 2
    r = hq.owner(f"{P}/tasks", {"tenant_id": "alpha", "title": "too deep", "idempotency_key": "deep-000001",
                                "assignee": "mimar", "parent_task_id": child["task_id"]})
    assert r.status_code == 422 and code(r) == "delegation_depth_exceeded"
    # even a direct insert cannot fake the depth: the trigger derives it
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql.execute("INSERT INTO hq.tasks (tenant_id, title, created_by, parent_task_id, idempotency_key, state, delegation_depth)"
                          " VALUES ('alpha', 'x', 'owner', %s, 'forged-depth-1', 'queued', 1)", (child["task_id"],))


def test_task_events_and_audit_are_written(hq, owner_sql):
    seed(hq)
    t = new_task(hq)
    kinds = [r[0] for r in owner_sql.execute("SELECT kind FROM hq.task_events WHERE task_id = %s ORDER BY event_id", (t["task_id"],))]
    assert kinds == ["created"]
    assert owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE action = 'task.create'").fetchone()[0] == 1


# ── grants ────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.usefixtures("caps_enforced")
def test_grant_issue_check_revoke_and_expiry(hq, owner_sql):
    seed(hq)
    t = new_task(hq)
    g = grant(hq, "mizan", ["broker__daftra_propose*"], task_ids=[t["task_id"]])
    chk = lambda op, task=t["task_id"]: ok(hq.agent("mizan", f"{P}/grants/check",  # noqa: E731
                                                    {"agent_id": "mizan", "tenant_id": "alpha", "operation": op, "task_id": task}))
    assert chk("broker__daftra_propose_invoice")["active"] is True
    assert chk("broker__daftra_post")["active"] is False
    other = new_task(hq)
    assert chk("broker__daftra_propose_invoice", other["task_id"])["active"] is False  # task-bound
    # agents cannot check someone else's grants
    assert hq.agent("mimar", f"{P}/grants/check", {"agent_id": "mizan", "tenant_id": "alpha", "operation": "x.y"}).status_code == 403
    # expiry: move the window into the past (as the table owner; the API cannot change validity at all)
    owner_sql.execute("UPDATE hq.grants SET valid_from = now() - interval '2 hours', valid_until = now() - interval '1 hour'"
                      " WHERE grant_id = %s", (g["grant_id"],))
    assert chk("broker__daftra_propose_invoice")["active"] is False
    g2 = grant(hq, "mizan", ["broker__daftra_propose*"])
    ok(hq.owner(f"{P}/grants/revoke", {"tenant_id": "alpha", "grant_id": g2["grant_id"], "reason": "done"}))
    assert chk("broker__daftra_propose_invoice")["active"] is False
    with pytest.raises(psycopg.errors.CheckViolation):  # revocation is irreversible, for every role
        owner_sql.execute("UPDATE hq.grants SET status = 'active', revoked_at = NULL WHERE grant_id = %s", (g2["grant_id"],))


def test_main_grants_only_to_td_a_agents_for_at_most_a_day(hq):
    seed(hq)
    body = {"tenant_id": "alpha", "grantee": "mizan", "operations": ["hq__task_update"], "ttl_seconds": 3600}
    assert ok(hq.agent("main", f"{P}/grants", body))["grantor"] == "agent:main"
    assert code(hq.agent("main", f"{P}/grants", {**body, "grantee": "main"})) == "main_grants_only_to_td_a_agents"
    assert code(hq.agent("main", f"{P}/grants", {**body, "grantee": "miyar"})) == "main_grants_only_to_td_a_agents"
    assert code(hq.agent("main", f"{P}/grants", {**body, "ttl_seconds": 2 * 86400})) == "main_grants_are_at_most_24h"
    assert code(hq.agent("mizan", f"{P}/grants", {**body, "grantee": "mimar"})) == "only_owner_or_main_grant"


# ── approvals ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def _approval(hq, t, action="broker__daftra_propose_invoice", digest=DIGEST_A):
    return ok(hq.agent("mizan", f"{P}/approvals/request", {"tenant_id": "alpha", "task_id": t["task_id"], "action": action,
                                                           "payload_digest": digest, "summary": {"amount_sar": "1150.00"}}))


def _consume(hq, t, req, action="broker__daftra_propose_invoice", digest=DIGEST_A):
    return hq.agent("mizan", f"{P}/approvals/consume", {"tenant_id": "alpha", "task_id": t["task_id"], "request_id": req,
                                                        "action": action, "payload_digest": digest})


@pytest.mark.usefixtures("caps_enforced")
def test_approval_flow_and_single_use(hq):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    grant(hq, "mizan", ["broker__daftra_propose*"])
    a = _approval(hq, t)
    assert a["created"] and a["approval"]["status"] == "pending"
    assert _approval(hq, t)["approval"]["request_id"] == a["approval"]["request_id"]  # one pending per (agent, task, action, digest)
    req = a["approval"]["request_id"]
    assert code(_consume(hq, t, req)) == "approval_not_approved"
    assert hq.agent("mizan", f"{P}/approvals/decide", {"tenant_id": "alpha", "request_id": req, "decision": "approve"}).status_code == 403
    ok(hq.owner(f"{P}/approvals/decide", {"tenant_id": "alpha", "request_id": req, "decision": "approve"}))
    assert code(_consume(hq, t, req, digest=DIGEST_B)) == "approval_digest_mismatch"   # content changed after approval
    assert ok(_consume(hq, t, req))["status"] == "used"
    r = _consume(hq, t, req)
    assert r.status_code == 409 and code(r) == "approval_already_used"                  # replay


@pytest.mark.usefixtures("caps_enforced")
def test_approval_expiry_and_inactive_grant_are_rejected(hq, owner_sql):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    req = _approval(hq, t)["approval"]["request_id"]
    ok(hq.owner(f"{P}/approvals/decide", {"tenant_id": "alpha", "request_id": req, "decision": "approve"}))
    assert code(_consume(hq, t, req)) == "grant_inactive"   # approved, but no active grant covers the action
    g = grant(hq, "mizan", ["broker__daftra_propose_invoice"])
    ok(hq.owner(f"{P}/grants/revoke", {"tenant_id": "alpha", "grant_id": g["grant_id"], "reason": "r"}))
    assert code(_consume(hq, t, req)) == "grant_inactive"
    grant(hq, "mizan", ["broker__daftra_propose_invoice"])
    owner_sql.execute("UPDATE hq.approvals SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 minute'"
                      " WHERE request_id = %s", (req,))
    assert code(_consume(hq, t, req)) == "approval_expired"
    # an expired pending request cannot be approved either
    req2 = _approval(hq, t, digest=DIGEST_B)["approval"]["request_id"]
    owner_sql.execute("UPDATE hq.approvals SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 minute'"
                      " WHERE request_id = %s", (req2,))
    assert code(hq.owner(f"{P}/approvals/decide", {"tenant_id": "alpha", "request_id": req2, "decision": "approve"})) == "approval_expired"


def test_approval_status_machine_is_enforced_in_the_database(hq, hq_db):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    req = _approval(hq, t)["approval"]["request_id"]
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:  # the agent cannot self-approve, even in raw SQL
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE hq.approvals SET status = 'approved', decided_by = 'owner:x', decided_at = now() WHERE request_id = %s",
                         (req,))


@pytest.mark.usefixtures("caps_enforced")
def test_concurrent_consumers_use_an_approval_exactly_once(hq, hq_db):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    grant(hq, "mizan", ["broker__daftra_propose_invoice"])
    req = _approval(hq, t)["approval"]["request_id"]
    ok(hq.owner(f"{P}/approvals/decide", {"tenant_id": "alpha", "request_id": req, "decision": "approve"}))
    results, barrier = [], threading.Barrier(6)

    def worker():
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        try:
            barrier.wait()
            from app.hq.db import hq_transaction
            with hq_transaction(conn, agent_principal("mizan")):
                store.verify_and_consume(conn, agent_principal("mizan"), tenant="alpha", request_id=req, task_id=t["task_id"],
                                         action="broker__daftra_propose_invoice", payload_digest=DIGEST_A)
            results.append("used")
        except store.HQError as e:
            results.append(e.code)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert sorted(results) == ["approval_already_used"] * 5 + ["used"]


# ── kill switch ───────────────────────────────────────────────────────────────────────────────────────────────────────
def test_kill_switch_scopes_and_owner_only(hq):
    seed(hq)
    pre = lambda a="mizan", t="alpha": ok(hq.agent(a, f"{P}/preflight", {"agent_id": a, "tenant_id": t,  # noqa: E731
                                                                          **({} if a == "main" else {"session_key": session_for(hq, a, t)})}))
    assert pre()["decision"] == "allow"
    assert hq.agent("main", f"{P}/kill-switch", {"scope": "*", "active": True}).status_code == 403
    ok(hq.owner(f"{P}/kill-switch", {"scope": "agent:mizan", "active": True, "reason": "test"}))
    assert pre()["reasons"] == ["kill_switch_agent"] and pre("mimar")["decision"] == "allow"
    ok(hq.owner(f"{P}/kill-switch", {"scope": "agent:mizan", "active": False}))
    ok(hq.owner(f"{P}/kill-switch", {"scope": "tenant:beta", "active": True}))
    assert pre("rawaj", "beta")["reasons"] == ["kill_switch_tenant"] and pre()["decision"] == "allow"
    ok(hq.owner(f"{P}/kill-switch", {"scope": "*", "active": True}))
    assert "kill_switch_global" in pre()["reasons"]
    assert pre("main")["reasons"] == ["kill_switch_global"]


def test_preflight_reports_readiness_tenant_and_grant(hq):
    seed(hq)
    r = ok(hq.owner(f"{P}/preflight", {"agent_id": "ibdaa", "tenant_id": "alpha"}))   # ibdaa cannot even be bound in alpha
    assert set(r["reasons"]) == {"agent_target", "tenant_forbidden"}
    assert code(hq.agent("ibdaa", f"{P}/preflight", {"agent_id": "ibdaa", "tenant_id": "alpha"})) == "session_binding_required"
    r = ok(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan", "session_key": session_for(hq, "mizan"), "operation": "broker__x"}))
    assert r["reasons"] == ["no_active_grant"]
    assert hq.agent("mizan", f"{P}/preflight", {"agent_id": "mimar"}).status_code == 403


# ── session keys (shared with B4; aligned in P2 Track C with what B4 actually shipped) ────────────────────────────────────
def test_session_key_convention():
    tid = "6f1c0e2a00004000800000000000000a"
    assert session_keys.build("main", "legacy") == "agent:main:app:owner"
    assert session_keys.build("main", tid) == f"agent:main:app:owner:{tid}"
    assert session_keys.unqualified("legacy") == "app:owner" and session_keys.unqualified(tid) == f"app:owner:{tid}"
    k = session_keys.build("mizan", tid)
    assert k == f"agent:mizan:app:owner:{tid}" and session_keys.parse(k).agent_id == "mizan"
    assert session_keys.parse("agent:main:app:owner").is_legacy_owner_thread
    assert session_keys.thread_of_key("agent:main:app:owner") == "legacy" and session_keys.thread_of_key(k) is None
    for bad in ("agent:mizan:app:owner", "agent:main:whatsapp:direct:+966", "agent:Main:app:owner", "agent:main:app:owner:" + tid.upper(),
                "agent:owner:app:owner:" + tid, "agent:main:app:owner:" + tid + "0", "agent:main:app:" + tid,
                "agent:main:app:6f1c0e2a-0000-4000-8000-000000000001", "app:owner", "hook:hq:abc", "agent:main:hook:hq:abc",
                " agent:main:app:owner", "agent:main:app:owner:legacy"):
        with pytest.raises(ValueError):
            session_keys.parse(bad)
    from app.basht_chat import _KEY_RE  # the existing engine-key validator accepts every key we build
    assert _KEY_RE.fullmatch(k) and _KEY_RE.fullmatch(session_keys.build("main", "legacy"))
