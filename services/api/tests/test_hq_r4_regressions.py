"""R1.2: the independent review R4's probes P1-P8, recast as regression tests (each one FAILED its original assertion against
R1.1 and now asserts the fixed behaviour), plus the per-finding tests for H2, H3, H4, M3, M4, M5, L5 and L6.

Original probes: scratchpad review_probe/py/test_r4_probes.py (R4 report section 4). Findings: BASHT_HQ_Lab/reports/R4.
"""
from uuid import uuid4

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import (DIGEST_A, DIGEST_B, P, agent_principal, as_principal, bind, code, new_task, ok, seed, session_for,
                              start)


def _multi(hq, owner_sql):
    """mizan serves two companies (the one-agent-many-companies case); a confidential record in each."""
    seed(hq, access={("mizan", "alpha"): "write", ("mizan", "beta"): "write", ("main", "alpha"): "write", ("main", "beta"): "write",
                     ("miyar", "alpha"): "read"})
    for t in ("alpha", "beta"):
        owner_sql.execute("INSERT INTO hq.knowledge_records (scope_kind, tenant_id, domain, title, body, source, confidence, sensitivity,"
                          " status, proposed_by, approved_by) VALUES ('tenant', %s, 'finance', 'Payroll note', %s, 't', 'high', 'confidential',"
                          " 'approved', 'owner', 'owner:x')", (t, f"CANARY-{t}"))


def _reserve(hq, key, step="create_invoice", digest=DIGEST_A, via="agent", **extra):
    body = {"session_key": key, "step": step, "payload_digest": digest, **extra}
    return hq.broker("mizan", f"{P}/effects/reserve", body) if via == "broker" else hq.agent("mizan", f"{P}/effects/reserve", body)


def _fx(hq, action, key, eff, via="broker", **body):
    payload = {"session_key": key, "effect_id": eff["effect_id"], **body}
    if via == "owner":
        return hq.owner(f"{P}/effects/{action}", {"tenant_id": eff["tenant_id"], "effect_id": eff["effect_id"], **body})
    return (hq.broker if via == "broker" else lambda a, p, b: hq.agent(a, p, b))("mizan", f"{P}/effects/{action}", payload)


def _bound(hq, tenant="alpha", agent="mizan"):
    t = new_task(hq, tenant=tenant, assignee=agent)
    start(hq, t, tenant=tenant)
    return t, bind(hq, t)


# ── P1 / H3: a read without a tenant never merges tenants ─────────────────────────────────────────────────────────────
def test_P1_multi_tenant_agent_search_is_bound_to_the_sessions_tenant(hq, owner_sql):
    _multi(hq, owner_sql)
    # unbound: refused (was: records of alpha AND beta in one call)
    r = hq.agent("mizan", f"{P}/knowledge/search", {"query": "Payroll"})
    assert r.status_code == 403 and code(r) == "session_binding_required"
    t, key = _bound(hq, "alpha")
    recs = ok(hq.agent("mizan", f"{P}/knowledge/search", {"query": "Payroll", "session_key": key}))["records"]
    assert sorted(r["tenant_id"] for r in recs) == ["alpha"] and all("beta" not in r["body"] for r in recs)
    r = hq.agent("mizan", f"{P}/knowledge/search", {"query": "Payroll", "session_key": key, "tenant_id": "beta"})
    assert r.status_code == 409 and code(r) == "tenant_not_bound"
    # main (unbound coordinator) must name the tenant; it never gets a merged read either
    assert code(hq.agent("main", f"{P}/knowledge/search", {"query": "Payroll"})) == "tenant_required"
    recs = ok(hq.agent("main", f"{P}/knowledge/search", {"query": "Payroll", "tenant_id": "beta"}))["records"]
    assert [r["tenant_id"] for r in recs] == ["beta"]
    assert code(hq.agent("main", f"{P}/tasks/list", {})) == "tenant_required"
    # the owner (app) is unchanged
    assert sorted(r["tenant_id"] for r in ok(hq.owner(f"{P}/knowledge/search", {"query": "Payroll"}))["records"]) == ["alpha", "beta"]


# Every tenant-data route a gateway can call: an unbound non-main agent is refused on each (H3 / H2), with a body that is
# otherwise valid, so the refusal is the binding rule and not body validation.
_T, _E = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
BOUND_ROUTE_BODIES = {
    "/tasks": {"tenant_id": "alpha", "title": "x", "idempotency_key": "k-0000000001"},
    "/tasks/get": {"tenant_id": "alpha", "task_id": _T},
    "/tasks/list": {"tenant_id": "alpha"},
    "/tasks/transition": {"tenant_id": "alpha", "task_id": _T, "to_state": "in_progress"},
    "/grants/check": {"agent_id": "mizan", "tenant_id": "alpha", "operation": "x.y"},
    "/approvals/request": {"tenant_id": "alpha", "task_id": _T, "action": "x.y", "payload_digest": DIGEST_A, "summary": {}},
    "/approvals/consume": {"tenant_id": "alpha", "task_id": _T, "request_id": _E, "action": "x.y", "payload_digest": DIGEST_A},
    "/effects/reserve": {"tenant_id": "alpha", "task_id": _T, "step": "s", "payload_digest": DIGEST_A},
    "/effects/get": {"tenant_id": "alpha", "effect_id": _E},
    "/effects/unknown": {"tenant_id": "alpha", "effect_id": _E, "error": "x"},
    "/usage": {"tenant_id": "alpha", "agent_id": "mizan", "cost_usd": "1"},
    "/preflight": {"agent_id": "mizan", "tenant_id": "alpha"},
    "/knowledge/propose": {"scope_kind": "tenant", "tenant_id": "alpha", "domain": "finance", "title": "t", "body": "b",
                           "source": "s", "confidence": "low", "sensitivity": "internal"},
    "/knowledge/search": {"query": "x", "tenant_id": "alpha"},
    "/gateway/tool-events": {"tool": "hq__task_read", "risk": "read", "params_digest": DIGEST_A, "outcome": "ok",
                             "tenant_id": "alpha"},
}


@pytest.mark.parametrize("path", sorted(BOUND_ROUTE_BODIES))
@pytest.mark.parametrize("agent", ["mizan", "mimar"])
def test_H3_every_gateway_tenant_data_route_requires_a_live_binding(hq, path, agent):
    seed(hq)
    body = {**BOUND_ROUTE_BODIES[path]}
    if path == "/usage" or path == "/preflight" or path == "/grants/check":
        body["agent_id"] = agent
    r = hq.agent(agent, P + path, body, auto_session=False)
    assert r.status_code == 403 and code(r) == "session_binding_required", (path, r.status_code, r.text)
    r = hq.agent(agent, P + path, {**body, "session_key": "hook:hq:never-bound"}, auto_session=False)
    if path == "/gateway/tool-events":
        assert r.status_code == 403 and code(r) == "session_binding_required"
    else:
        assert r.status_code == 404 and code(r) == "session_not_bound", (path, r.status_code, r.text)


def test_H3_an_expired_or_revoked_binding_stops_every_call(hq, owner_sql):
    seed(hq)
    t, key = _bound(hq)
    assert ok(hq.agent("mizan", f"{P}/tasks/get", {"session_key": key}))["task_id"] == t["task_id"]
    b = ok(hq.agent("mizan", f"{P}/sessions/binding", {"agent_id": "mizan", "session_key": key}))
    ok(hq.owner(f"{P}/sessions/unbind", {"binding_id": b["binding_id"]}))
    assert code(hq.agent("mizan", f"{P}/tasks/get", {"session_key": key})) == "session_not_bound"
    assert code(hq.broker("mizan", f"{P}/effects/reserve", {"session_key": key, "step": "s", "payload_digest": DIGEST_A})) \
        == "session_not_bound"


# ── P2 / H4(a): a re-planned payload or a renamed step cannot execute while the class is unresolved ───────────────────
def test_P2_new_payload_or_renamed_step_while_unknown_is_refused(hq):
    seed(hq)
    t, key = _bound(hq)
    r1 = ok(_reserve(hq, key))
    assert r1["execute"] is True and r1["effect"]["action_class"] == "create_invoice"
    ok(_fx(hq, "in_flight", key, r1["effect"]))
    ok(_fx(hq, "unknown", key, r1["effect"], via="agent", error="timeout"))
    for variant in ({"digest": DIGEST_B}, {"step": "create_invoice_2"}, {"step": "create_invoice-3", "digest": DIGEST_B}):
        r = _reserve(hq, key, **variant)
        assert r.status_code == 409 and code(r) == "effect_unresolved", variant
        d = r.json()["detail"]
        assert d["blocking_effect_id"] == r1["effect"]["effect_id"] and d["blocking_state"] == "unknown"
    r = _reserve(hq, key, step="x", action="create_invoice", digest=DIGEST_B, via="broker")   # the route-derived class wins
    assert code(r) == "effect_unresolved"
    assert ok(_reserve(hq, key))["execute"] is False                                         # the identical request: same record
    assert ok(_reserve(hq, key, step="send_reminder"))["execute"] is True                    # another class is unaffected
    # pending and in_flight block the class too, not only unknown
    p = ok(_reserve(hq, key, step="pay_bill"))["effect"]
    assert code(_reserve(hq, key, step="pay_bill", digest=DIGEST_B)) == "effect_unresolved"
    ok(_fx(hq, "in_flight", key, p))
    assert code(_reserve(hq, key, step="pay_bill", digest=DIGEST_B)) == "effect_unresolved"
    # once the owner reconciled it, the class is open again (a found effect is confirmed: a NEW payload is a new effect)
    ok(_fx(hq, "reconcile", key, r1["effect"], via="owner", result="found", found_ref="daftra:invoice:9"))
    assert ok(_reserve(hq, key, digest=DIGEST_B))["execute"] is True


def test_H4_the_database_refuses_a_second_unresolved_effect_of_a_class(hq, owner_sql):
    seed(hq)
    t, key = _bound(hq)
    ok(_reserve(hq, key))
    with pytest.raises(psycopg.errors.UniqueViolation):
        owner_sql.execute("INSERT INTO hq.effects (tenant_id, idempotency_key, agent_id, task_id, step, action_class, payload_digest)"
                          " VALUES ('alpha', encode(sha256(convert_to('mizan|' || %(t)s || '|other|' || %(d)s, 'UTF8')), 'hex'),"
                          " 'mizan', %(t)s::uuid, 'other', 'create_invoice', %(d)s)", {"t": t["task_id"], "d": DIGEST_B})


# ── P3 / H4(b): an agent cannot declare its effect failed (or not found) and retry it ─────────────────────────────────
def test_P3_agent_cannot_fail_or_retry_and_retry_needs_owner_reconcile(hq, hq_db):
    seed(hq)
    t, key = _bound(hq)
    eff = ok(_reserve(hq, key, step="s"))["effect"]
    assert code(_fx(hq, "fail", key, eff, via="agent", error="said no")) == "effect_outcome_broker_only"   # was: 200
    assert code(_fx(hq, "in_flight", key, eff, via="agent")) == "effect_outcome_broker_only"
    assert code(_fx(hq, "confirm", key, eff, via="agent", effect_ref="x:1")) == "effect_outcome_broker_only"
    assert code(_fx(hq, "retry", key, eff, via="agent")) == "effect_outcome_broker_only"                  # was: execute:true
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:   # and in raw SQL
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE hq.effects SET state = 'failed', last_error = 'x' WHERE effect_id = %s", (eff["effect_id"],))
    ok(_fx(hq, "in_flight", key, eff))
    ok(_fx(hq, "fail", key, eff, error="provider said 400"))                  # the broker reports a definite failure...
    r = _fx(hq, "retry", key, eff)
    assert r.status_code == 409 and code(r) == "effect_requires_owner_reconcile"   # ...which alone never re-opens it
    assert _fx(hq, "reconcile", key, eff, via="agent", result="not_found").status_code == 403
    ok(_fx(hq, "reconcile", key, eff, via="owner", result="not_found"))
    retry = ok(_fx(hq, "retry", key, eff))
    assert retry["execute"] is True and retry["effect"]["attempt"] == 2


# ── P4 / M3: a preflight without a tenant evaluates the bound tenant's holds, or is refused ───────────────────────────
def test_P4_preflight_without_tenant_evaluates_the_bound_tenants_hold(hq, owner_sql):
    seed(hq)
    t, key = _bound(hq)
    ok(hq.agent("miyar", f"{P}/oversight/holds", {"scope_kind": "tenant", "tenant_id": "alpha", "reason": "suspicious",
                                                  "evidence_refs": ["ev:1"]}))
    pre = ok(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan", "session_key": key}))             # no tenant named
    assert pre["decision"] == "deny" and pre["reasons"] == ["oversight_hold"] and pre["tenant_id"] == "alpha"
    assert code(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan"})) == "session_binding_required"   # was: allow
    assert code(hq.agent("main", f"{P}/preflight", {"agent_id": "main"})) == "tenant_required"              # main: name it
    assert ok(hq.agent("main", f"{P}/preflight", {"agent_id": "main", "tenant_id": "alpha"}))["reasons"] == ["oversight_hold"]
    assert ok(hq.agent("main", f"{P}/preflight", {"agent_id": "main", "tenant_id": "beta"}))["decision"] == "allow"
    # the tenant kill switch is evaluated the same way
    ok(hq.owner(f"{P}/kill-switch", {"scope": "tenant:alpha", "active": True}))
    assert "kill_switch_tenant" in ok(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan", "session_key": key}))["reasons"]
    # main's governed effects without a binding: explicit tenant, holds evaluated
    mt = new_task(hq, assignee="main")
    start(hq, mt)
    r = hq.agent("main", f"{P}/effects/reserve", {"tenant_id": "alpha", "task_id": mt["task_id"], "step": "s", "payload_digest": DIGEST_A})
    assert r.status_code == 423 and "oversight_hold" in r.json()["detail"]["reasons"]
    assert code(hq.agent("main", f"{P}/effects/reserve", {"step": "s", "payload_digest": DIGEST_A})) == "tenant_required"


# ── P5 / M4: overseers read only the tenants they can read, unless the owner grants all-tenants ───────────────────────
def test_P5_overseer_reads_findings_and_audit_only_of_its_tenants(hq, hq_db):
    seed(hq, access={("mizan", "alpha"): "write", ("mizan", "beta"): "write", ("haseen", "beta"): "read", ("main", "alpha"): "write"})
    ok(hq.agent("haseen", f"{P}/oversight/alerts", {"severity": "high", "finding": "beta payroll file shows IBAN SA..",
                                                    "tenant_id": "beta"}))
    ok(hq.agent("haseen", f"{P}/oversight/alerts", {"severity": "low", "finding": "global: key rotation overdue"}))
    ok(hq.agent("haseen", f"{P}/oversight/holds", {"scope_kind": "tenant", "tenant_id": "beta", "reason": "x", "evidence_refs": ["e"]}))
    new_task(hq, tenant="alpha")                                    # audit rows of alpha
    lists = lambda a: (ok(hq.agent(a, f"{P}/oversight/alerts/list", {}))["alerts"],  # noqa: E731
                       ok(hq.agent(a, f"{P}/audit/list", {"limit": 500}))["events"],
                       ok(hq.agent(a, f"{P}/oversight/holds/list", {}))["holds"])
    alerts, audit, holds = lists("miyar")                           # miyar: NO tenant access
    assert {a["tenant_id"] for a in alerts} == {None} and len(alerts) == 1      # only the global finding (was: beta's too)
    assert {e["tenant_id"] for e in audit} == {None} and audit
    assert holds == []
    alerts, audit, holds = lists("haseen")                          # haseen: beta only
    assert {a["tenant_id"] for a in alerts} == {None, "beta"} and {e["tenant_id"] for e in audit} <= {None, "beta"}
    assert len(holds) == 1
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as conn:     # RLS alone, no WHERE clause
        assert conn.execute("SELECT count(*) FROM hq.oversight_alerts WHERE tenant_id IS NOT NULL").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM hq.audit_events WHERE tenant_id IS NOT NULL").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM hq.oversight_holds").fetchone()[0] == 0
    # explicit owner decision: all-tenants oversight for miyar (seeded OFF); an overseer cannot grant it to itself
    assert code(hq.agent("miyar", f"{P}/oversight/scope", {"agent_id": "miyar", "all_tenants": True})) == "owner_only"
    assert code(hq.agent("main", f"{P}/oversight/scope", {"agent_id": "miyar", "all_tenants": True})) == "oversight_endpoint_forbidden"
    ok(hq.owner(f"{P}/oversight/scope", {"agent_id": "miyar", "all_tenants": True}))
    alerts, audit, holds = lists("miyar")
    assert {a["tenant_id"] for a in alerts} == {None, "beta"} and "alpha" in {e["tenant_id"] for e in audit} and len(holds) == 1
    assert {a["tenant_id"] for a in lists("haseen")[0]} == {None, "beta"}        # per overseer
    ok(hq.owner(f"{P}/oversight/scope", {"agent_id": "miyar", "all_tenants": False}))
    assert {a["tenant_id"] for a in lists("miyar")[0]} == {None}


# ── P6 / M5: one agent cannot starve another agent's audit export ─────────────────────────────────────────────────────
def test_P6_main_flooding_the_export_does_not_starve_mizan(hq, owner_sql):
    seed(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 5 WHERE name = 'gateway_events_per_gateway_per_minute'")
    owner_sql.execute("UPDATE hq.limits SET value = 6 WHERE name = 'gateway_events_per_agent_per_minute'")
    ev = lambda i: {"tool": "hq__task_read", "risk": "read", "params_digest": DIGEST_A, "outcome": "ok", "run_id": f"r{i}",  # noqa: E731
                    "tool_call_id": f"c{i}"}
    for i in range(6):
        ok(hq.agent("main", f"{P}/gateway/tool-events", ev(i)))
    assert code(hq.agent("main", f"{P}/gateway/tool-events", ev(6))) == "gateway_audit_rate_limited"   # main hits ITS quota
    key = session_for(hq, "mizan")
    r = ok(hq.agent("mizan", f"{P}/gateway/tool-events", {**ev(99), "session_key": key}))               # was: 429
    assert r["duplicate"] is False and r["bound"] is True
    assert ok(hq.agent("main", f"{P}/gateway/tool-events", ev(3)))["duplicate"] is True                 # idempotency kept


# ── P7 / H2: a TD-A-signed request asserting another agent must also present that agent's live binding ────────────────
def test_P7_td_a_key_asserting_mizan_needs_a_live_mizan_binding_for_the_tenant(hq):
    seed(hq, access={("mizan", "alpha"): "write", ("mizan", "beta"): "write", ("main", "alpha"): "write"})
    t = new_task(hq, tenant="beta", assignee="mizan")
    assert code(hq.agent("main", f"{P}/tasks/get", {"tenant_id": "beta", "task_id": t["task_id"]})) == "task_not_found"
    # the forger (main's exec with the TD-A key) asserts mizan without a binding: refused (was: beta's task returned)
    r = hq.agent("mizan", f"{P}/tasks/get", {"tenant_id": "beta", "task_id": t["task_id"]}, auto_session=False)
    assert r.status_code == 403 and code(r) == "session_binding_required"
    # with a session the CP bound for mizan in ALPHA, beta stays out of reach
    _, alpha_key = _bound(hq, "alpha")
    assert code(hq.agent("mizan", f"{P}/tasks/get", {"session_key": alpha_key, "tenant_id": "beta", "task_id": t["task_id"]})) \
        == "tenant_not_bound"
    # and it cannot record outcomes, retry or move the budget even inside a live binding (broker-only / advisory)
    eff = ok(hq.agent("mizan", f"{P}/effects/reserve", {"session_key": alpha_key, "step": "s", "payload_digest": DIGEST_A}))["effect"]
    assert code(hq.agent("mizan", f"{P}/effects/fail", {"session_key": alpha_key, "effect_id": eff["effect_id"], "error": "x"})) \
        == "effect_outcome_broker_only"
    assert ok(hq.agent("mizan", f"{P}/usage", {"session_key": alpha_key, "agent_id": "mizan", "cost_usd": "1"}))["advisory"] is True
    # residual risk, stated as a test: DURING a live binding of mizan to the beta task, a holder of that session key can act as
    # mizan on that one task (docs/hq/HQ-CONTROL-PLANE-COORDINATION.md section 7.6)
    beta_key = bind(hq, t)
    assert ok(hq.agent("mizan", f"{P}/tasks/get", {"session_key": beta_key}))["tenant_id"] == "beta"


# ── P8 / L5: overseers propose only evidence / remediation requests ───────────────────────────────────────────────────
def test_P8_overseers_cannot_create_work_only_evidence_or_remediation_requests(hq, hq_db):
    seed(hq)
    body = {"tenant_id": "alpha", "title": "rotate keys", "assignee": "mimar"}
    r = hq.agent("haseen", f"{P}/tasks", {**body, "idempotency_key": "k-" + uuid4().hex})
    assert r.status_code == 403 and code(r) == "oversight_task_kind_forbidden"
    ok(hq.owner(f"{P}/tenants/access", {"agent_id": "haseen", "tenant_id": "alpha", "access": "write"}))   # even with write access
    assert code(hq.agent("haseen", f"{P}/tasks", {**body, "idempotency_key": "k-" + uuid4().hex})) == "oversight_task_kind_forbidden"
    ok(hq.owner(f"{P}/tenants/access", {"agent_id": "haseen", "tenant_id": "alpha", "access": "read"}))
    for kind in ("evidence_request", "remediation_request"):
        t = ok(hq.agent("haseen", f"{P}/tasks", {**body, "kind": kind, "idempotency_key": "k-" + uuid4().hex}))["task"]
        assert (t["state"], t["kind"], t["created_by"], t["assignee"]) == ("proposed", kind, "agent:haseen", "mimar")
    assert code(hq.agent("haseen", f"{P}/tasks", {**body, "tenant_id": "gamma", "kind": "evidence_request",
                                                  "idempotency_key": "k-" + uuid4().hex})) == "tenant_forbidden"
    # only the OWNER accepts it (R5 L5: not main); the overseer never moves it
    assert hq.agent("haseen", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "assigned"}).status_code == 403
    assert code(hq.agent("main", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "assigned"})) \
        == "oversight_request_needs_owner_decision"
    assert ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "assigned"}))["state"] == "assigned"
    # the database refuses an overseer's 'work' task or a non-proposed request in raw SQL
    for kind, state in (("work", "proposed"), ("evidence_request", "assigned")):
        with as_principal(hq_db.runtime_dsn, agent_principal("haseen")) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state, kind)"
                             " VALUES ('alpha', 'x', 'agent:haseen', %s, %s, %s)", ("k-" + uuid4().hex, state, kind))


# ── L6: chain heads for external anchoring, and tail truncation detection ─────────────────────────────────────────────
def _truncate_tail(owner_sql, table, trigger, n):
    owner_sql.execute(f"ALTER TABLE hq.{table} DISABLE TRIGGER {trigger}")
    owner_sql.execute(f"DELETE FROM hq.{table} WHERE seq IN (SELECT seq FROM hq.{table} ORDER BY seq DESC LIMIT {n})")
    owner_sql.execute(f"ALTER TABLE hq.{table} ENABLE TRIGGER {trigger}")


def test_L6_audit_heads_and_tail_truncation(hq, owner_sql):
    seed(hq)
    for _ in range(3):
        new_task(hq)
    ok(hq.agent("miyar", f"{P}/oversight/alerts", {"severity": "low", "finding": "x"}))
    heads = ok(hq.owner(f"{P}/audit/heads", {}))
    assert set(heads["heads"]) == {"audit_events", "oversight_alerts", "gateway_tool_events"} and heads["ok"] is True
    h = heads["heads"]["audit_events"]
    assert h["rows"] >= 3 and len(h["head_hash"]) == 64
    assert heads["heads"]["gateway_tool_events"] == {"rows": 0, "head_seq": None, "head_hash": None}
    assert code(hq.agent("miyar", f"{P}/audit/heads", {})) == "owner_only"
    assert code(hq.agent("main", f"{P}/audit/heads", {})) == "oversight_endpoint_forbidden"
    anchor = {"audit_events": {"seq": h["head_seq"], "hash": h["head_hash"], "rows": h["rows"]},
              "oversight_alerts": {"seq": heads["heads"]["oversight_alerts"]["head_seq"],
                                   "hash": heads["heads"]["oversight_alerts"]["head_hash"]}}
    new_task(hq)                                                    # the chain grows past the anchor: still fine
    later = ok(hq.owner(f"{P}/audit/heads", {"anchors": anchor}))
    assert later["ok"] is True and later["anchors"]["audit_events"]["status"] == "ok"
    # someone with table-owner rights deletes the newest rows: the chain still VERIFIES (prefix of a valid chain) ...
    _truncate_tail(owner_sql, "audit_events", "audit_events_append_only", 3)
    assert ok(hq.owner(f"{P}/audit/verify", method="GET"))["audit_events"]["ok"] is True
    # ... but the stored anchor detects it
    r = ok(hq.owner(f"{P}/audit/heads", {"anchors": anchor}))
    assert r["ok"] is False and r["anchors"]["audit_events"]["status"] == "truncated" and r["chains_verify"]["audit_events"] is True
    assert r["anchors"]["oversight_alerts"]["status"] == "ok"
    bad = {"oversight_alerts": {**anchor["oversight_alerts"], "hash": "0" * 64}}
    assert ok(hq.owner(f"{P}/audit/heads", {"anchors": bad}))["anchors"]["oversight_alerts"]["status"] == "anchor_mismatch"
    assert hq.owner(f"{P}/audit/heads", {"anchors": {"other_chain": {"seq": 1, "hash": "0" * 64}}}).status_code == 422


def test_L6_a_truncated_then_regrown_chain_is_detected(hq, owner_sql):
    seed(hq)
    new_task(hq)
    h = ok(hq.owner(f"{P}/audit/heads", {}))["heads"]["audit_events"]
    anchor = {"audit_events": {"seq": h["head_seq"], "hash": h["head_hash"]}}
    _truncate_tail(owner_sql, "audit_events", "audit_events_append_only", 2)
    for _ in range(3):
        new_task(hq)                                                # new rows get new seqs: the head is past the anchor again
    r = ok(hq.owner(f"{P}/audit/heads", {"anchors": anchor}))
    assert r["anchors"]["audit_events"]["status"] == "anchor_row_missing" and r["ok"] is False
