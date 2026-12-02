"""Owner review point 6: budgets. check_budget(agent) -> allow/deny; hard DENY at 100 %; alert flags at 50 % and 80 %; global and
per-agent caps; the deny reaches the preflight and blocks an effect reservation.

R1.2 (R4 H2): budgets enforce owner- or BROKER-recorded usage only; usage a gateway records is advisory (stored, not counted)."""
from tests.hq_support import *  # noqa: F403
from tests.hq_support import DIGEST_A, P, code, new_task, ok, seed, session_for, start


def _session(hq, agent, tenant):
    return session_for(hq, agent, tenant)   # what the broker presents when it records the agent's usage


def _usage(hq, agent, cost, tenant="alpha", by="broker"):
    body = {"tenant_id": tenant, "agent_id": agent, "cost_usd": str(cost), "tokens_in": 1000, "tokens_out": 200}
    if by == "owner":
        return hq.owner(f"{P}/usage", body)
    if by == "gateway":
        return hq.agent(agent, f"{P}/usage", {**body, "session_key": _session(hq, agent, tenant)})
    return hq.broker(agent, f"{P}/usage", {**body, "session_key": _session(hq, agent, tenant)})


def _check(hq, agent):
    return ok(hq.agent(agent, f"{P}/budget/check", {"agent_id": agent}))


def test_per_agent_cap_flags_at_50_80_and_hard_denies_at_100(hq):
    seed(hq)
    ok(hq.owner(f"{P}/budgets", {"scope_kind": "agent", "agent_id": "mizan", "period": "day", "cap_usd": "10"}))
    assert _check(hq, "mizan")["decision"] == "allow"
    r = ok(_usage(hq, "mizan", "4.99"))
    assert r["decision"] == "allow" and r["alert_level"] == 0 and r["crossed"] == []
    r = ok(_usage(hq, "mizan", "0.01"))
    assert r["alert_level"] == 50 and r["crossed"] == [{"scope_kind": "agent", "period": "day", "threshold": 50}]
    r = ok(_usage(hq, "mizan", "3"))
    assert r["decision"] == "allow" and r["alert_level"] == 80 and r["budgets"][0]["alerts"] == {"50": True, "80": True, "100": False}
    r = ok(_usage(hq, "mizan", "1.999999"))
    assert r["decision"] == "allow" and r["budgets"][0]["spent_usd"] == "9.999999"
    r = ok(_usage(hq, "mizan", "0.000001"))
    assert r["decision"] == "deny" and r["alert_level"] == 100
    assert _check(hq, "mizan")["decision"] == "deny"
    assert _check(hq, "mimar")["decision"] == "allow"  # another agent is unaffected by mizan's cap


def test_global_cap_denies_everyone_once_the_sum_reaches_it(hq):
    seed(hq)
    ok(hq.owner(f"{P}/budgets", {"scope_kind": "global", "period": "month", "cap_usd": "5"}))
    ok(_usage(hq, "mizan", "3"))
    assert _check(hq, "rawaj")["decision"] == "allow"
    r = ok(_usage(hq, "rawaj", "2", tenant="beta"))
    assert r["decision"] == "deny"
    for agent in ("mizan", "rawaj", "mimar", "main"):
        assert _check(hq, agent)["decision"] == "deny"


def test_budget_deny_reaches_preflight_and_blocks_effects(hq):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    ok(hq.owner(f"{P}/budgets", {"scope_kind": "agent", "agent_id": "mizan", "period": "day", "cap_usd": "1"}))
    ok(_usage(hq, "mizan", "1"))
    pre = ok(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan", "tenant_id": "alpha", "task_id": t["task_id"]}))
    assert (pre["decision"], pre["reasons"], pre["tenant_id"], pre["task_id"]) == ("deny", ["budget_exhausted"], "alpha", t["task_id"])
    r = hq.agent("mizan", f"{P}/effects/reserve", {"tenant_id": "alpha", "task_id": t["task_id"], "step": "media.generate",
                                                   "payload_digest": DIGEST_A})
    assert r.status_code == 423 and r.json()["detail"] == {"code": "effect_paused", "reasons": ["budget_exhausted"]}
    # raising the cap (owner) lifts the deny
    ok(hq.owner(f"{P}/budgets", {"scope_kind": "agent", "agent_id": "mizan", "period": "day", "cap_usd": "4"}))
    assert _check(hq, "mizan")["decision"] == "allow"


def test_threshold_crossings_are_audited_once(hq, owner_sql):
    seed(hq)
    ok(hq.owner(f"{P}/budgets", {"scope_kind": "agent", "agent_id": "mizan", "period": "day", "cap_usd": "2"}))
    for _ in range(5):
        ok(_usage(hq, "mizan", "0.5"))
    rows = owner_sql.execute("SELECT outcome, detail->>'notify_owner' FROM hq.audit_events WHERE action = 'budget.threshold'"
                             " ORDER BY seq").fetchall()
    assert rows == [("crossed_50", "false"), ("crossed_80", "true"), ("crossed_100", "true")]  # 80 % and 100 % notify the owner


def test_budget_authority(hq):
    seed(hq)
    assert code(hq.agent("main", f"{P}/budgets", {"scope_kind": "global", "period": "day", "cap_usd": "1"})) == "owner_only"
    assert hq.agent("mizan", f"{P}/budget/check", {"agent_id": "rawaj"}).status_code == 403
    key = _session(hq, "mizan", "alpha")
    assert hq.broker("mizan", f"{P}/usage", {"session_key": key, "agent_id": "rawaj", "cost_usd": "1"}).status_code == 403
    assert code(hq.broker("mizan", f"{P}/usage", {"tenant_id": "beta", "agent_id": "mizan", "cost_usd": "1"})) \
        == "session_binding_required"
    assert code(hq.broker("mizan", f"{P}/usage", {"session_key": key, "tenant_id": "beta", "agent_id": "mizan",
                                                  "cost_usd": "1"})) == "tenant_not_bound"
    assert hq.owner(f"{P}/budgets", {"scope_kind": "global", "agent_id": "mizan", "period": "day", "cap_usd": "1"}).status_code == 422
    assert ok(hq.owner(f"{P}/budget/check", {"agent_id": "rawaj"}))["decision"] == "allow"


def test_gateway_recorded_usage_is_advisory_and_never_moves_the_budget(hq, owner_sql):
    """R4 H2: main's exec holding the TD-A key could forge (or omit) usage as any TD-A agent. Gateway samples are stored for
    visibility but budgets enforce only what the owner or the broker (executor) recorded."""
    seed(hq)
    ok(hq.owner(f"{P}/budgets", {"scope_kind": "agent", "agent_id": "mizan", "period": "day", "cap_usd": "1"}))
    r = ok(_usage(hq, "mizan", "5", by="gateway"))
    assert r["advisory"] is True and r["decision"] == "allow" and r["budgets"][0]["spent_usd"] == "0"
    assert owner_sql.execute("SELECT recorded_by, cost_usd::text FROM hq.usage_samples").fetchall() == [("agent:mizan", "5.000000")]
    r = ok(_usage(hq, "mizan", "1"))                                   # the broker's sample counts
    assert r["advisory"] is False and r["decision"] == "deny"
    assert ok(_usage(hq, "mizan", "0", by="owner"))["advisory"] is False
