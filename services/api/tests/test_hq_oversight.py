"""Owner review point 7: oversight precautionary holds + the append-only, hash-chained audit and alert trails.

Only miyar/haseen through the TD-B gateway place a HOLD (task | agent | tenant) with reason, evidence and a TTL (default 4 h, max
24 h). A hold pauses effectful actions, grants nothing, is lifted only by the owner (never by main, never by the holder) or expires
with an alert, cannot target the owner channel, is rate-limited, and is always written to oversight_alerts flagged for the owner.
"""
from datetime import datetime, timedelta

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import DIGEST_A, OWNER, P, agent_principal, as_principal, code, new_task, ok, seed, session_for, start

EVIDENCE = ["audit:seq:12", "daftra:journal:2026-11:44"]


def _hold(hq, agent="miyar", **body):
    payload = {"scope_kind": "task", "reason": "duplicate vendor payment pattern", "evidence_refs": EVIDENCE, **body}
    return hq.agent(agent, f"{P}/oversight/holds", payload)


def _setup(hq):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    return t


def _reserve(hq, t, step="daftra.payment", agent="mizan"):
    return hq.agent(agent, f"{P}/effects/reserve", {"tenant_id": "alpha", "task_id": t["task_id"], "step": step,
                                                    "payload_digest": DIGEST_A})


def test_overseer_hold_pauses_effects_and_writes_an_owner_alert(hq, owner_sql):
    t = _setup(hq)
    r = ok(_hold(hq, tenant_id="alpha", task_id=t["task_id"]))
    hold = r["hold"]
    assert r["owner_notification"]["required"] is True and hold["notify_owner"] is True and hold["source_agent"] == "miyar"
    ttl = datetime.fromisoformat(hold["expires_at"]) - datetime.fromisoformat(hold["created_at"])
    assert timedelta(hours=4) - timedelta(seconds=5) < ttl <= timedelta(hours=4)              # default TTL 4 h
    alert = owner_sql.execute("SELECT kind, source_agent, notify_owner, hold_id::text FROM hq.oversight_alerts").fetchall()
    assert alert == [("hold_placed", "miyar", True, hold["hold_id"])]
    pre = ok(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan", "tenant_id": "alpha", "task_id": t["task_id"]}))
    assert (pre["decision"], pre["reasons"]) == ("deny", ["oversight_hold"])                # codes only: no finding, no evidence
    assert set(pre) == {"decision", "reasons", "tenant_id", "task_id"}
    res = _reserve(hq, t)
    assert res.status_code == 423 and res.json()["detail"]["reasons"] == ["oversight_hold"]
    other = new_task(hq)
    start(hq, other)
    assert ok(_reserve(hq, other))["execute"] is True                                       # task scope: other tasks unaffected


def test_agent_and_tenant_scopes(hq):
    t = _setup(hq)
    ok(_hold(hq, agent="haseen", scope_kind="agent", agent_id="mizan"))
    assert _reserve(hq, t).status_code == 423
    assert ok(hq.agent("mimar", f"{P}/preflight", {"agent_id": "mimar", "session_key": session_for(hq, "mimar")}))["decision"] \
        == "allow"
    ok(_hold(hq, scope_kind="tenant", tenant_id="beta"))
    assert "oversight_hold" in ok(hq.agent("rawaj", f"{P}/preflight", {"agent_id": "rawaj",
                                                                       "session_key": session_for(hq, "rawaj", "beta")}))["reasons"]


def test_ttl_bounds(hq):
    t = _setup(hq)
    assert code(_hold(hq, tenant_id="alpha", task_id=t["task_id"], ttl_seconds=24 * 3600 + 1)) == "hold_ttl_out_of_range"
    assert code(_hold(hq, tenant_id="alpha", task_id=t["task_id"], ttl_seconds=10)) == "hold_ttl_out_of_range"
    h = ok(_hold(hq, tenant_id="alpha", task_id=t["task_id"], ttl_seconds=24 * 3600))["hold"]
    assert datetime.fromisoformat(h["expires_at"]) - datetime.fromisoformat(h["created_at"]) <= timedelta(hours=24)


def test_only_td_b_overseers_place_holds_and_main_never_touches_oversight(hq):
    t = _setup(hq)
    body = {"tenant_id": "alpha", "task_id": t["task_id"]}
    for agent in ("main", "mizan", "mimar"):
        r = _hold(hq, agent=agent, **body)
        assert r.status_code == 403 and code(r) == "oversight_endpoint_forbidden"
    assert code(hq.owner(f"{P}/oversight/holds", {"scope_kind": "task", "reason": "r", "evidence_refs": ["x"], **body})) \
        == "oversight_endpoint_forbidden"
    # main is refused on EVERY oversight / audit endpoint, before any of them runs
    for method, path, payload in [("POST", "/oversight/holds/list", {}), ("POST", "/oversight/holds/lift", {"hold_id": t["task_id"]}),
                                  ("POST", "/oversight/holds/sweep", None), ("POST", "/oversight/alerts", {"severity": "low", "finding": "x"}),
                                  ("POST", "/oversight/alerts/list", {}), ("POST", "/oversight/alerts/ack", {"alert_id": t["task_id"]}),
                                  ("GET", "/oversight/verify", None), ("POST", "/audit/list", {}), ("GET", "/audit/verify", None)]:
        r = hq.agent("main", P + path, payload, method=method)
        assert r.status_code == 403 and code(r) == "oversight_endpoint_forbidden", path


def test_a_hold_grants_no_execution_powers(hq):
    t = _setup(hq)
    ok(_hold(hq, tenant_id="alpha", task_id=t["task_id"]))
    assert code(_reserve(hq, t, agent="miyar")) == "session_binding_required"   # (and the store refuses: test_hq_effects)
    assert hq.agent("miyar", f"{P}/kill-switch", {"scope": "*", "active": True}).status_code == 403
    assert hq.agent("miyar", f"{P}/grants", {"tenant_id": "alpha", "grantee": "mizan", "operations": ["x"], "ttl_seconds": 60}).status_code == 403
    assert hq.agent("miyar", f"{P}/approvals/decide", {"tenant_id": "alpha", "request_id": t["task_id"], "decision": "approve"}).status_code == 403
    assert hq.agent("miyar", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "cancelled"}).status_code == 403


def test_only_the_owner_lifts_a_hold(hq):
    t = _setup(hq)
    hold = ok(_hold(hq, tenant_id="alpha", task_id=t["task_id"]))["hold"]
    lift = {"hold_id": hold["hold_id"], "reason": "reviewed"}
    assert code(hq.agent("main", f"{P}/oversight/holds/lift", lift)) == "oversight_endpoint_forbidden"
    assert code(hq.agent("miyar", f"{P}/oversight/holds/lift", lift)) == "only_owner_lifts_holds"   # not the holder
    assert code(hq.agent("haseen", f"{P}/oversight/holds/lift", lift)) == "only_owner_lifts_holds"  # not the other overseer
    assert _reserve(hq, t).status_code == 423
    lifted = ok(hq.owner(f"{P}/oversight/holds/lift", lift))
    assert lifted["active"] is False and lifted["lifted_by"].startswith("owner")
    assert code(hq.owner(f"{P}/oversight/holds/lift", lift)) == "hold_not_active"
    assert ok(_reserve(hq, t))["execute"] is True
    kinds = [a["kind"] for a in ok(hq.owner(f"{P}/oversight/alerts/list", {}))["alerts"]]
    assert kinds == ["hold_lifted", "hold_placed"]


def test_holds_cannot_be_lifted_or_extended_in_raw_sql_by_anyone_but_the_functions(hq, hq_db, owner_sql):
    t = _setup(hq)
    hold = ok(_hold(hq, tenant_id="alpha", task_id=t["task_id"]))["hold"]
    for principal in (agent_principal("main"), agent_principal("miyar"), OWNER):
        with as_principal(hq_db.runtime_dsn, principal) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the runtime role has no UPDATE on holds at all
                conn.execute("UPDATE hq.oversight_holds SET lifted_at = now(), lifted_by = 'owner' WHERE hold_id = %s", (hold["hold_id"],))
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as conn:  # the holder cannot use the owner's lift function
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT hq.lift_hold(%s, 'owner:forged', 'x')", (hold["hold_id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # even the table owner cannot extend a hold
        owner_sql.execute("UPDATE hq.oversight_holds SET expires_at = expires_at + interval '1 hour' WHERE hold_id = %s", (hold["hold_id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("DELETE FROM hq.oversight_holds WHERE hold_id = %s", (hold["hold_id"],))
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as conn:  # TD-A cannot place one in SQL either
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM hq.place_hold('agent', NULL, NULL, 'mizan', 'r', '[\"e\"]', 3600)")
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as conn:
        assert conn.execute("SELECT count(*) FROM hq.oversight_holds").fetchone()[0] == 0  # nor read them


def test_expiry_at_ttl_lifts_the_pause_and_alerts_the_owner_once(hq, owner_sql):
    t = _setup(hq)
    hold = ok(_hold(hq, tenant_id="alpha", task_id=t["task_id"], ttl_seconds=60))["hold"]
    # time travel for the test only: the table owner moves the hold into the past with the guard disabled
    owner_sql.execute("ALTER TABLE hq.oversight_holds DISABLE TRIGGER holds_guard")
    owner_sql.execute("UPDATE hq.oversight_holds SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 hour'"
                      " WHERE hold_id = %s", (hold["hold_id"],))
    owner_sql.execute("ALTER TABLE hq.oversight_holds ENABLE TRIGGER holds_guard")
    assert ok(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan", "tenant_id": "alpha", "task_id": t["task_id"]}))["decision"] == "allow"
    assert ok(hq.owner(f"{P}/oversight/holds/sweep"))["expired_alerted"] == 0  # the preflight already swept it
    alerts = ok(hq.owner(f"{P}/oversight/alerts/list", {"unacked_only": True}))["alerts"]
    assert [(a["kind"], a["notify_owner"]) for a in alerts] == [("hold_expired", True), ("hold_placed", True)]
    assert ok(hq.owner(f"{P}/oversight/holds/list", {"active_only": True}))["holds"] == []
    assert code(hq.owner(f"{P}/oversight/holds/lift", {"hold_id": hold["hold_id"]})) == "hold_not_active"


def test_owner_channel_and_overseers_are_not_targetable(hq):
    _setup(hq)
    for target in ("owner", "owner-app"):
        assert code(_hold(hq, scope_kind="agent", agent_id=target)) == "hold_target_not_allowed"
    assert code(_hold(hq, scope_kind="agent", agent_id="haseen")) == "hold_target_not_allowed"
    bad = hq.agent("miyar", f"{P}/oversight/holds", {"scope_kind": "agent", "agent_id": "agent:main:app:owner", "reason": "r",
                                                     "evidence_refs": ["x"]})
    assert bad.status_code == 422                                  # a session/channel key is not even a valid target shape
    assert hq.agent("miyar", f"{P}/oversight/holds", {"scope_kind": "channel", "reason": "r", "evidence_refs": ["x"]}).status_code == 422
    assert code(_hold(hq, scope_kind="agent", agent_id="nobody")) == "hold_target_invalid"


def test_holds_never_block_the_owner(hq):
    t = _setup(hq)
    ok(_hold(hq, scope_kind="tenant", tenant_id="alpha"))
    ok(_hold(hq, agent="haseen", scope_kind="agent", agent_id="main"))
    # the owner keeps deciding, granting, switching and reading while holds are active
    ok(hq.owner(f"{P}/grants", {"tenant_id": "alpha", "grantee": "mizan", "operations": ["x.y"], "ttl_seconds": 60}))
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "blocked"}))
    ok(hq.owner(f"{P}/kill-switch", {"scope": "agent:rawaj", "active": True}))
    assert len(ok(hq.owner(f"{P}/oversight/holds/list", {}))["holds"]) == 2


def test_hold_requires_evidence_and_tenant_access(hq):
    seed(hq, access={("mizan", "alpha"): "write"})  # overseers have no access to alpha in this setup
    t = new_task(hq)
    assert hq.agent("miyar", f"{P}/oversight/holds", {"scope_kind": "task", "tenant_id": "alpha", "task_id": t["task_id"],
                                                      "reason": "r", "evidence_refs": []}).status_code == 422
    assert code(_hold(hq, tenant_id="alpha", task_id=t["task_id"])) == "hold_forbidden"


def test_holds_are_rate_limited_per_overseer(hq):
    seed(hq)
    for i in range(6):
        ok(_hold(hq, scope_kind="tenant", tenant_id="alpha", reason=f"r{i}"))
    r = _hold(hq, scope_kind="tenant", tenant_id="alpha", reason="r7")
    assert r.status_code == 429 and code(r) == "hold_rate_limited"
    assert ok(_hold(hq, agent="haseen", scope_kind="tenant", tenant_id="alpha"))["hold"]["source_agent"] == "haseen"


# ── findings + append-only hash chains ────────────────────────────────────────────────────────────────────────────────
def test_findings_go_to_the_owner_and_only_overseers_raise_them(hq):
    seed(hq)
    a = ok(hq.agent("haseen", f"{P}/oversight/alerts", {"severity": "high", "finding": "token in logs", "evidence_refs": ["railway:log:9"],
                                                       "tenant_id": "alpha"}))
    assert a["owner_notification"]["required"] is True
    assert hq.agent("mizan", f"{P}/oversight/alerts", {"severity": "low", "finding": "x"}).status_code == 403
    assert hq.owner(f"{P}/oversight/alerts", {"severity": "low", "finding": "x"}).status_code == 403
    listed = ok(hq.agent("miyar", f"{P}/oversight/alerts/list", {}))["alerts"]
    assert [x["alert_id"] for x in listed] == [a["alert_id"]]
    assert hq.agent("miyar", f"{P}/oversight/alerts/ack", {"alert_id": a["alert_id"]}).status_code == 403
    ok(hq.owner(f"{P}/oversight/alerts/ack", {"alert_id": a["alert_id"]}))
    assert ok(hq.owner(f"{P}/oversight/alerts/list", {"unacked_only": True}))["alerts"] == []


def test_the_runtime_role_cannot_write_or_forge_the_trails(hq, hq_db):
    seed(hq)
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as conn:
        for sql in ("INSERT INTO hq.oversight_alerts (kind, source_agent, severity, finding, notify_owner, hash)"
                    " VALUES ('finding', 'miyar', 'low', 'x', true, '\\x00')",
                    "UPDATE hq.oversight_alerts SET finding = 'x'", "DELETE FROM hq.audit_events",
                    "INSERT INTO hq.audit_events (actor, action, outcome, hash) VALUES ('x', 'x.y', 'ok', '\\x00')",
                    "SELECT hq.alert_insert('hold_placed', 'miyar', 'high', 'forged', '[]', NULL, NULL, true)",
                    "TRUNCATE hq.audit_events"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute(sql)


def test_audit_and_alert_chains_verify_and_detect_tampering(hq, owner_sql):
    t = _setup(hq)
    ok(_hold(hq, tenant_id="alpha", task_id=t["task_id"]))
    ok(hq.agent("haseen", f"{P}/oversight/alerts", {"severity": "medium", "finding": "f1"}))
    ok(hq.agent("haseen", f"{P}/oversight/alerts", {"severity": "medium", "finding": "f2"}))
    v = ok(hq.agent("miyar", f"{P}/audit/verify", method="GET"))
    assert v["ok"] is True and v["audit_events"]["rows_checked"] >= 10 and v["oversight_alerts"]["rows_checked"] == 3
    head = v["audit_events"]["head_hash"]
    assert len(head) == 64
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # append-only for the table owner too
        owner_sql.execute("UPDATE hq.audit_events SET outcome = 'forged' WHERE seq = 3")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("TRUNCATE hq.audit_events")
    # a superuser who disables the guard and edits a row is still caught by the chain
    owner_sql.execute("ALTER TABLE hq.audit_events DISABLE TRIGGER audit_events_append_only")
    owner_sql.execute("UPDATE hq.audit_events SET outcome = 'forged' WHERE seq = 3")
    owner_sql.execute("ALTER TABLE hq.audit_events ENABLE TRIGGER audit_events_append_only")
    v = ok(hq.owner(f"{P}/audit/verify", method="GET"))
    assert v["ok"] is False and v["audit_events"]["first_bad_seq"] == 3 and v["oversight_alerts"]["ok"] is True
    # deleting an alert breaks the link at the next row
    owner_sql.execute("ALTER TABLE hq.oversight_alerts DISABLE TRIGGER alerts_append_only")
    owner_sql.execute("DELETE FROM hq.oversight_alerts WHERE seq = (SELECT min(seq) + 1 FROM hq.oversight_alerts)")
    owner_sql.execute("ALTER TABLE hq.oversight_alerts ENABLE TRIGGER alerts_append_only")
    v = ok(hq.owner(f"{P}/oversight/verify", method="GET"))
    assert v["oversight_alerts"]["ok"] is False and v["oversight_alerts"]["first_bad_seq"] is not None


def test_refusals_are_audited_even_though_their_transaction_rolled_back(hq, owner_sql):
    t = _setup(hq)
    hq.agent("miyar", f"{P}/oversight/holds/lift", {"hold_id": t["task_id"]})
    hq.agent("main", f"{P}/kill-switch", {"scope": "*", "active": True})
    rows = owner_sql.execute("SELECT actor, action, outcome FROM hq.audit_events WHERE outcome LIKE 'refused:%' ORDER BY seq").fetchall()
    assert ("agent:miyar", "refused.hold_lift", "refused:only_owner_lifts_holds") in rows
    assert ("agent:main", "refused.kill_switch", "refused:owner_only") in rows
