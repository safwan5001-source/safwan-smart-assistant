"""R1.1: gateway tool-call audit export - POST /gateway/tool-events, append-only and hash-chained, metadata only, rate-limited.
The request body is the record the engine plugin's after_tool_call exporter builds (plugins/basht-hq/lib/audit-export.mjs)."""
import hashlib
from datetime import datetime, timezone

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import DIGEST_A, P, agent_principal, as_principal, code, new_task, ok, seed, session_for


def _record(agent="mizan", tool="broker__daftra_read_invoices", **over):
    """Exactly the exporter's record shape."""
    rec = {"gateway": "TD-B" if agent in ("miyar", "haseen") else "TD-A", "at": datetime.now(timezone.utc).isoformat(),
           "agent_id": agent, "run_id": "run-1", "tool_call_id": "call-1", "session_key_digest": None, "tool": tool, "risk": "read",
           "task_id": None, "params_digest": DIGEST_A, "outcome": "ok", "duration_ms": 12}
    rec.update(over)
    return rec


def _send(hq, rec, agent=None, bound=True):
    """R1.2 (R4 H2): a TD-A agent other than main exports only from a live bound session; by default the record carries one."""
    a = agent or rec.get("agent_id") or "mizan"
    if bound and a not in ("main", "miyar", "haseen") and "session_key" not in rec and rec.get("session_key_digest") is None:
        rec = {**rec, "session_key": session_for(hq, a, "beta" if a == "rawaj" else "alpha")}
    return hq.agent(a, f"{P}/gateway/tool-events", rec)


def test_append_the_exporters_record_as_is(hq, owner_sql):
    seed(hq)
    r = ok(_send(hq, _record()))
    assert r["duplicate"] is False and r["bound"] is True and r["tenant_id"] == "alpha"
    assert code(_send(hq, _record(tool_call_id="call-x"), bound=False)) == "session_binding_required"   # R4 H2
    again = ok(_send(hq, _record()))                              # a retried export of the same host tool call
    assert again["duplicate"] is True and again["seq"] == r["seq"]
    row = owner_sql.execute("SELECT gateway, agent_id, tool, outcome, run_id, tool_call_id FROM hq.gateway_tool_events").fetchall()
    assert row == [("TD-A", "mizan", "broker__daftra_read_invoices", "ok", "run-1", "call-1")]
    ok(_send(hq, _record(run_id=None, tool_call_id="http-direct-operator-1", outcome="unknown")))  # E-07 operator path: no runId
    assert ok(_send(hq, _record(agent="main", tool="hq__task_read", run_id="m1")))["bound"] is False      # main: unbound allowed


def test_bound_session_sets_tenant_and_task_and_mismatched_claims_are_kept_as_evidence(hq):
    seed(hq)
    t, other = new_task(hq), new_task(hq)
    ok(hq.owner(f"{P}/sessions/bind", {"agent_id": "mizan", "session_key": "hook:hq:w1", "tenant_id": "alpha", "task_id": t["task_id"]}))
    r = ok(_send(hq, _record(session_key="hook:hq:w1", session_key_digest=None)))
    assert r["bound"] is True and (r["tenant_id"], r["task_id"]) == ("alpha", t["task_id"])
    digest = hashlib.sha256(b"agent:mizan:hook:hq:w1").hexdigest()[:32]   # what the exporter sends: a digest of ctx.sessionKey
    r = ok(_send(hq, _record(tool_call_id="call-2", session_key_digest=digest, task_id=other["task_id"])))
    assert r["bound"] is True and r["task_id"] == t["task_id"] and r["claimed_task_id"] == other["task_id"]
    assert code(_send(hq, _record(tool_call_id="call-3", session_key="hook:hq:w1", tenant_id="beta"))) == "tenant_not_bound"
    assert code(_send(hq, _record(tool_call_id="call-4", session_key="hook:hq:w1", session_key_digest="0" * 32))) \
        == "session_key_digest_mismatch"


def test_unbound_events_cannot_write_into_another_tenant(hq):
    """Unbound exports exist only for main (and TD-B); a reported tenant is access-checked, a task without a tenant is a claim."""
    seed(hq, access={("main", "alpha"): "write", ("mizan", "alpha"): "write"})
    t = new_task(hq)
    m = lambda **kw: _record(agent="main", tool="hq__task_read", **kw)  # noqa: E731
    r = ok(_send(hq, m(tenant_id="alpha", task_id=t["task_id"])))
    assert (r["tenant_id"], r["task_id"], r["claimed_task_id"]) == ("alpha", t["task_id"], None)
    assert code(_send(hq, m(tool_call_id="c2", tenant_id="beta"))) == "tenant_forbidden"
    r = ok(_send(hq, m(tool_call_id="c3", task_id=t["task_id"])))                  # task without tenant: unverified claim only
    assert r["task_id"] is None and r["claimed_task_id"] == t["task_id"]
    assert code(_send(hq, _record(tool_call_id="c4", tenant_id="alpha"), bound=False)) == "session_binding_required"


def test_who_may_append(hq):
    seed(hq)
    assert ok(_send(hq, _record(agent="main", tool="hq__task_create", run_id="run-main")))
    assert code(_send(hq, _record(agent="main", tool="exec", run_id="run-main", tool_call_id="c9"))) == "main_exports_governed_tools_only"
    assert ok(_send(hq, _record(agent="haseen", tool="broker__railway_read_status")))  # TD-B appends through its own gateway
    assert code(_send(hq, _record(agent_id="rawaj"), agent="mizan")) == "event_of_another_agent"
    assert code(_send(hq, _record(gateway="TD-B"), agent="mizan")) == "event_of_another_gateway"
    assert code(hq.owner(f"{P}/gateway/tool-events", _record())) == "gateway_principals_only"
    for extra in ({"params": {"amount": 1}}, {"result": "secret"}, {"note": "free text"}):
        assert _send(hq, {**_record(), **extra}).status_code == 422, extra       # no free-text payloads
    assert _send(hq, _record(tool="broker daftra; DROP")).status_code == 422
    assert _send(hq, _record(params_digest="not-a-digest")).status_code == 422


def test_rate_limit(hq, owner_sql):
    seed(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 3 WHERE name = 'gateway_events_per_agent_per_minute'")
    for i in range(3):
        ok(_send(hq, _record(tool_call_id=f"c{i}")))
    r = _send(hq, _record(tool_call_id="c9"))
    assert r.status_code == 429 and code(r) == "gateway_audit_rate_limited"
    assert ok(_send(hq, _record(tool_call_id="c1")))["duplicate"] is True       # a retry of a recorded call is never limited
    assert ok(_send(hq, _record(agent="mimar", tool_call_id="c9")))             # per agent
    # R1.2 (R4 M5): no shared per-gateway quota on the append path, so one agent can never starve another
    owner_sql.execute("UPDATE hq.limits SET value = 5 WHERE name = 'gateway_events_per_gateway_per_minute'")
    for i in range(3):
        ok(_send(hq, _record(agent="rawaj", tool_call_id=f"r{i}")))
    assert ok(_send(hq, _record(agent="mimar", tool_call_id="m2")))             # TD-A total is 8 > 5: still accepted
    assert ok(_send(hq, _record(agent="miyar", tool_call_id="m1")))
    # the owner can give one agent its own quota
    owner_sql.execute("INSERT INTO hq.limits (name, value) VALUES ('gateway_events_per_minute_agent_rawaj', 4)")
    ok(_send(hq, _record(agent="rawaj", tool_call_id="r3")))
    assert code(_send(hq, _record(agent="rawaj", tool_call_id="r4"))) == "gateway_audit_rate_limited"


def test_chain_is_verified_with_the_others_and_detects_tampering(hq, owner_sql):
    seed(hq)
    for i in range(4):
        ok(_send(hq, _record(tool_call_id=f"c{i}")))
    v = ok(hq.agent("miyar", f"{P}/audit/verify", method="GET"))
    assert v["ok"] is True and v["gateway_tool_events"]["rows_checked"] == 4 and len(v["gateway_tool_events"]["head_hash"]) == 64
    assert code(hq.agent("main", f"{P}/audit/gateway-events", {})) == "oversight_endpoint_forbidden"
    assert len(ok(hq.owner(f"{P}/audit/gateway-events", {}))["events"]) == 4
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("UPDATE hq.gateway_tool_events SET outcome = 'ok' WHERE seq = 2")
    owner_sql.execute("ALTER TABLE hq.gateway_tool_events DISABLE TRIGGER gateway_events_append_only")
    owner_sql.execute("UPDATE hq.gateway_tool_events SET outcome = 'error' WHERE seq = (SELECT min(seq) + 1 FROM hq.gateway_tool_events)")
    owner_sql.execute("ALTER TABLE hq.gateway_tool_events ENABLE TRIGGER gateway_events_append_only")
    v = ok(hq.owner(f"{P}/oversight/verify", method="GET"))
    assert v["ok"] is False and v["gateway_tool_events"]["ok"] is False and v["audit_events"]["ok"] is True


def test_the_runtime_role_cannot_forge_or_read_the_export(hq, hq_db):
    seed(hq)
    ok(_send(hq, _record()))
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
        assert conn.execute("SELECT count(*) FROM hq.gateway_tool_events").fetchone()[0] == 0
    for sql in ("INSERT INTO hq.gateway_tool_events (gateway, agent_id, tool, risk, params_digest, outcome, hash)"
                f" VALUES ('TD-A', 'mizan', 'x', 'read', '{DIGEST_A}', 'ok', '\\x00')",
                "UPDATE hq.gateway_tool_events SET outcome = 'ok'", "DELETE FROM hq.gateway_tool_events",
                "UPDATE hq.limits SET value = 100000"):
        with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as conn:  # main cannot append a native-tool event even in SQL
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("SELECT * FROM hq.gateway_event_append('exec', 'read', %s, 'ok', NULL, NULL, NULL, NULL, NULL, NULL, NULL,"
                         " NULL, NULL)", (DIGEST_A,))
