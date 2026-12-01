"""R1.2 (independent review R4 M8 / H4): the BROKER principal, the executor of external effects.

  * its own key HQ_BROKER_SECRET and context string basht-hq-broker-v1; it needs neither gateway key;
  * it executes only for TD-A agents (never miyar/haseen/owner) and only on the routes in app.hq.auth.BROKER_ROUTES;
  * it presents the acted-for agent's live session binding, like a gateway;
  * it is the only principal that claims (in_flight), confirms, fails and retries effects, and its usage is what budgets count.
Contract: docs/hq/HQ-CONTROL-PLANE-COORDINATION.md section 7.
"""
import secrets
import threading
import time

import psycopg
import pytest

from app.hq import store
from app.hq.auth import BROKER_ROUTES, broker_sign, gw_sign
from app.hq.db import hq_transaction
from app.hq.router import router as hq_router
from tests.hq_support import *  # noqa: F403
from tests.hq_support import (BROKER_SECRET, DIGEST_A, P, SVC_SECRET, TDA_SECRET, bind, broker_principal, code, grant,
                              new_task, ok, seed, start)


def _bound_task(hq, agent="mizan", tenant="alpha"):
    t = new_task(hq, tenant=tenant, assignee=agent)
    start(hq, t, tenant=tenant)
    return t, bind(hq, t)


def _raw_broker(hq, path, body, *, secret=BROKER_SECRET, agent="mizan", gw="BROKER", signer="broker", nonce=None):
    import json
    raw = json.dumps(body).encode()
    ts, nonce = int(time.time()), nonce or secrets.token_urlsafe(24)
    if signer == "broker":
        sig = broker_sign(secret.encode(), "POST", path, ts, nonce, raw, agent)
    else:  # the gateway canonical string with gw = BROKER: must not verify (context separation)
        sig = gw_sign(secret.encode(), gw, "POST", path, ts, nonce, raw, agent)
    return hq.c.post(path, content=raw, headers={"x-hq-gw": gw, "x-hq-agent": agent, "x-hq-ts": str(ts), "x-hq-nonce": nonce,
                                                 "x-hq-sig": sig, "content-type": "application/json"})


# ── signing ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_broker_signs_with_its_own_key_and_context(hq):
    seed(hq)
    t, key = _bound_task(hq)
    body = {"agent_id": "mizan", "session_key": key}
    assert ok(_raw_broker(hq, f"{P}/sessions/binding", body))["task_id"] == t["task_id"]
    assert _raw_broker(hq, f"{P}/sessions/binding", body, secret=TDA_SECRET).status_code == 401      # a TD-A key is not the broker's
    assert _raw_broker(hq, f"{P}/sessions/binding", body, signer="gw").status_code == 401           # gw-v1 context with BROKER
    assert _raw_broker(hq, f"{P}/sessions/binding", body, secret=SVC_SECRET).status_code == 401
    # and the broker key cannot sign as a gateway
    r = hq.agent("mizan", f"{P}/sessions/binding", body, secret=BROKER_SECRET)
    assert r.status_code == 401
    nonce = "broker-replay-0123456789abcdef"
    assert _raw_broker(hq, f"{P}/sessions/binding", body, nonce=nonce).status_code == 200
    assert _raw_broker(hq, f"{P}/sessions/binding", body, nonce=nonce).status_code == 401           # replay
    # nonces are domain-separated: the same nonce value as a gateway is a different nonce
    assert hq.agent("mizan", f"{P}/sessions/binding", body, nonce=nonce).status_code == 200


def test_broker_executes_only_for_td_a_agents(hq):
    seed(hq)
    for agent in ("miyar", "haseen"):
        r = hq.broker(agent, f"{P}/sessions/binding", {"agent_id": agent, "session_key": "hook:hq:x1"})
        assert r.status_code == 403 and code(r) == "agent_not_in_gateway_domain", agent
    r = _raw_broker(hq, f"{P}/sessions/binding", {"agent_id": "owner", "session_key": "hook:hq:x1"}, agent="owner")
    assert r.status_code == 403 and code(r) == "agent_not_in_gateway_domain"
    r = hq.broker("masar", f"{P}/sessions/binding", {"agent_id": "masar", "session_key": "hook:hq:x1"})  # no trust domain yet
    assert r.status_code == 403 and code(r) == "agent_not_in_gateway_domain"


@pytest.mark.parametrize("broker_key, tda", [
    (None, TDA_SECRET),                     # not configured
    ("short-broker-key", TDA_SECRET),       # too short
    (TDA_SECRET, TDA_SECRET),               # shared with the TD-A gateway
    (SVC_SECRET, TDA_SECRET),               # equal to the BFF key
])
def test_misconfigured_broker_key_fails_closed(hq, monkeypatch, broker_key, tda):
    if broker_key is None:
        monkeypatch.delenv("HQ_BROKER_SECRET")
    else:
        monkeypatch.setenv("HQ_BROKER_SECRET", broker_key)
    r = hq.broker("mizan", f"{P}/sessions/binding", {"agent_id": "mizan", "session_key": "hook:hq:x1"},
                  secret=broker_key if broker_key and len(broker_key) >= 32 else BROKER_SECRET)
    assert r.status_code == 503 and code(r) == "hq_broker_unconfigured"
    gw = hq.agent("main", f"{P}/agents", method="GET")
    if broker_key == TDA_SECRET:   # a shared key also takes the gateway down: the principals are never interchangeable
        assert gw.status_code == 503 and code(gw) == "hq_gateway_unconfigured"
    else:
        assert gw.status_code == 200


def test_the_broker_needs_no_gateway_key(hq, monkeypatch):
    seed(hq)
    t, key = _bound_task(hq)
    monkeypatch.delenv("HQ_GATEWAY_TDA_SECRET")
    monkeypatch.delenv("HQ_GATEWAY_TDB_SECRET")
    assert hq.agent("main", f"{P}/agents", method="GET").status_code == 503       # the gateways are down...
    r = ok(hq.broker("mizan", f"{P}/effects/reserve", {"session_key": key, "step": "daftra.invoice.create", "payload_digest": DIGEST_A,
                                                       "action": "daftra.invoice.create"}))
    assert r["execute"] is True                                                 # ...the broker is not
    eff = r["effect"]
    assert ok(hq.broker("mizan", f"{P}/effects/in_flight", {"session_key": key, "effect_id": eff["effect_id"]}))["state"] == "in_flight"
    assert ok(hq.broker("mizan", f"{P}/effects/confirm", {"session_key": key, "effect_id": eff["effect_id"],
                                                          "effect_ref": "daftra:invoice:1"}))["state"] == "confirmed"


# ── route allowlist ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_every_route_outside_the_allowlist_refuses_the_broker_before_body_validation(hq):
    seed(hq)
    names = {r.endpoint.__name__ for r in hq_router.routes}
    assert BROKER_ROUTES <= names, BROKER_ROUTES - names                        # the allowlist names real endpoints
    assert BROKER_ROUTES == {"hq_session_binding", "hq_preflight", "hq_effect_reserve", "hq_effect_in_flight",
                             "hq_effect_confirm", "hq_effect_unknown", "hq_effect_fail", "hq_effect_retry", "hq_effect_get",
                             "hq_approval_consume", "hq_usage", "hq_broker_event",
                             # P2 Track C: cross-task duplicate check / legacy proposal path, egress grant check
                             "hq_business_check", "hq_business_legacy_reserve", "hq_business_legacy_resolve", "hq_egress_check",
                             # Phase 3 (P2-R M7): the persistent search meter
                             "hq_search_consume",
                             # Phase 4 (track V2): approved brand assets for the visual quality gate
                             "hq_visual_asset_gate"}
    refused = 0
    for route in hq_router.routes:
        method = sorted(route.methods)[0]
        r = hq.broker("mizan", route.path, None if method == "GET" else {"garbage": True}, method=method, auto_session=False)
        if route.endpoint.__name__ in BROKER_ROUTES:
            assert not (r.status_code == 403 and code(r) == "broker_route_forbidden"), route.path
        else:
            assert r.status_code == 403 and code(r) == "broker_route_forbidden", (route.path, r.status_code, r.text)
            refused += 1
    assert refused == len(hq_router.routes) - len(BROKER_ROUTES) >= 35


def test_broker_cannot_reach_oversight_or_owner_powers(hq):
    seed(hq)
    t, key = _bound_task(hq)
    for path, body in (("/oversight/holds", {"scope_kind": "agent", "agent_id": "mizan", "reason": "x", "evidence_refs": ["e"]}),
                       ("/oversight/alerts/list", {}), ("/audit/list", {}), ("/effects/reconcile", {}), ("/sessions/bind", {}),
                       ("/tasks/transition", {}), ("/approvals/decide", {}), ("/gateway/tool-events", {}), ("/tasks", {})):
        r = hq.broker("mizan", P + path, body)
        assert r.status_code == 403 and code(r) == "broker_route_forbidden", path


# ── session binding ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_broker_calls_are_bound_to_the_acted_for_agents_live_session(hq):
    seed(hq)
    t, key = _bound_task(hq)
    other, other_key = _bound_task(hq)
    res = {"step": "daftra.invoice.create", "payload_digest": DIGEST_A, "action": "daftra.invoice.create"}
    assert code(hq.broker("mizan", f"{P}/effects/reserve", {**res, "tenant_id": "alpha", "task_id": t["task_id"]},
                          auto_session=False)) == "session_binding_required"
    assert code(hq.broker("mizan", f"{P}/effects/reserve", {**res, "session_key": "hook:hq:nope"})) == "session_not_bound"
    assert code(hq.broker("mizan", f"{P}/effects/reserve", {**res, "session_key": key, "task_id": other["task_id"]})) == "task_not_bound"
    assert code(hq.broker("mizan", f"{P}/effects/reserve", {**res, "session_key": key, "tenant_id": "beta"})) == "tenant_not_bound"
    assert code(hq.broker("mimar", f"{P}/effects/reserve", {**res, "session_key": key})) == "session_not_bound"  # mizan's session
    eff = ok(hq.broker("mizan", f"{P}/effects/reserve", {**res, "session_key": key}))["effect"]
    assert eff["task_id"] == t["task_id"] and eff["agent_id"] == "mizan"
    # an effect of task t cannot be driven through the session of another task
    r = hq.broker("mizan", f"{P}/effects/in_flight", {"session_key": other_key, "effect_id": eff["effect_id"]})
    assert r.status_code == 409 and code(r) == "effect_not_bound"
    pre = ok(hq.broker("mizan", f"{P}/preflight", {"agent_id": "mizan", "session_key": key}))
    assert (pre["decision"], pre["tenant_id"], pre["task_id"]) == ("allow", "alpha", t["task_id"])


def test_broker_for_unbound_main_must_name_the_tenant(hq):
    seed(hq)
    t = new_task(hq, assignee="main")
    start(hq, t)
    res = {"step": "daftra.invoice.create", "payload_digest": DIGEST_A, "action": "daftra.invoice.create"}
    assert code(hq.broker("main", f"{P}/effects/reserve", res)) == "tenant_required"
    assert code(hq.broker("main", f"{P}/effects/reserve", {**res, "tenant_id": "alpha"})) == "task_required"
    assert ok(hq.broker("main", f"{P}/effects/reserve", {**res, "tenant_id": "alpha", "task_id": t["task_id"]}))["execute"] is True
    assert code(hq.broker("main", f"{P}/preflight", {"agent_id": "main"})) == "tenant_required"


# ── effect protocol ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_full_effect_protocol_with_approval_usage_and_broker_events(hq, owner_sql):
    seed(hq)
    t, key = _bound_task(hq)
    grant(hq, "mizan", ["daftra.invoice.create"])
    req = ok(hq.agent("mizan", f"{P}/approvals/request", {"session_key": key, "action": "daftra.invoice.create",
                                                          "payload_digest": DIGEST_A, "summary": {"total": "10"}}))
    rid = req["approval"]["request_id"]
    ok(hq.owner(f"{P}/approvals/decide", {"tenant_id": "alpha", "request_id": rid, "decision": "approve"}))
    used = ok(hq.broker("mizan", f"{P}/approvals/consume", {"session_key": key, "request_id": rid, "action": "daftra.invoice.create",
                                                             "payload_digest": DIGEST_A}))
    assert used["status"] == "used"
    r = ok(hq.broker("mizan", f"{P}/effects/reserve", {"session_key": key, "step": "daftra.invoice.create", "payload_digest": DIGEST_A,
                                                       "action": "daftra.invoice.create"}))
    eff = r["effect"]
    assert r["execute"] is True and eff["action_class"] == "daftra.invoice.create"
    claim = ok(hq.broker("mizan", f"{P}/effects/in_flight", {"session_key": key, "effect_id": eff["effect_id"], "lease_seconds": 60}))
    assert claim["state"] == "in_flight"
    r = hq.broker("mizan", f"{P}/effects/in_flight", {"session_key": key, "effect_id": eff["effect_id"]})
    assert r.status_code == 409 and code(r) == "effect_not_pending"            # exactly one claim
    done = ok(hq.broker("mizan", f"{P}/effects/confirm", {"session_key": key, "effect_id": eff["effect_id"],
                                                          "effect_ref": "daftra:invoice:77"}))
    assert done["state"] == "confirmed"
    assert ok(hq.owner(f"{P}/tasks/get", {"tenant_id": "alpha", "task_id": t["task_id"]}))["effect_status"] == "confirmed"
    usage = ok(hq.broker("mizan", f"{P}/usage", {"session_key": key, "agent_id": "mizan", "cost_usd": "0.25"}))
    assert usage["advisory"] is False
    ev = ok(hq.broker("mizan", f"{P}/broker/events", {"session_key": key, "event": "daftra.invoice.sent", "outcome": "ok",
                                                       "effect_id": eff["effect_id"], "params_digest": DIGEST_A, "risk": "write"}))
    row = owner_sql.execute("SELECT actor, gateway, agent_id, tenant_id, task_id::text, action, outcome, effect_id::text"
                            " FROM hq.audit_events WHERE seq = %s", (ev["seq"],)).fetchone()
    assert row == ("broker", "BROKER", "mizan", "alpha", t["task_id"], "broker.daftra.invoice.sent", "ok", eff["effect_id"])
    rows = owner_sql.execute("SELECT actor, gateway FROM hq.audit_events WHERE action IN ('effect.in_flight', 'effect.confirm')"
                             " ORDER BY seq").fetchall()
    assert rows == [("broker", "BROKER"), ("broker", "BROKER")]
    assert ok(hq.owner(f"{P}/audit/verify", method="GET"))["ok"] is True


def test_in_flight_rechecks_holds_and_a_paused_send_can_be_failed_definitively(hq):
    seed(hq)
    t, key = _bound_task(hq)
    eff = ok(hq.broker("mizan", f"{P}/effects/reserve", {"session_key": key, "step": "s1", "payload_digest": DIGEST_A,
                                                       "action": "s1"}))["effect"]
    ok(hq.agent("haseen", f"{P}/oversight/holds", {"scope_kind": "tenant", "tenant_id": "alpha", "reason": "check",
                                                   "evidence_refs": ["ev:1"]}))
    r = hq.broker("mizan", f"{P}/effects/in_flight", {"session_key": key, "effect_id": eff["effect_id"]})
    assert r.status_code == 423 and code(r) == "effect_paused" and r.json()["detail"]["reasons"] == ["oversight_hold"]
    assert ok(hq.broker("mizan", f"{P}/effects/fail", {"session_key": key, "effect_id": eff["effect_id"],
                                                       "error": "not sent: paused by hold"}))["state"] == "failed"


def test_broker_events_are_rate_limited_per_agent(hq, owner_sql):
    seed(hq)
    t, key = _bound_task(hq)
    _, mimar_key = _bound_task(hq, agent="mimar")
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'broker_events_per_agent_per_minute'")
    for _ in range(2):
        ok(hq.broker("mizan", f"{P}/broker/events", {"session_key": key, "event": "probe", "outcome": "ok"}))
    r = hq.broker("mizan", f"{P}/broker/events", {"session_key": key, "event": "probe", "outcome": "ok"})
    assert r.status_code == 429 and code(r) == "broker_audit_rate_limited"
    assert ok(hq.broker("mimar", f"{P}/broker/events", {"session_key": mimar_key, "event": "probe", "outcome": "ok"}))
    assert hq.broker("mizan", f"{P}/broker/events", {"session_key": key, "event": "Bad Event", "outcome": "ok"}).status_code == 422


def test_concurrent_claims_of_one_effect_send_exactly_once(hq, hq_db):
    seed(hq)
    t, key = _bound_task(hq)
    eff = ok(hq.agent("mizan", f"{P}/effects/reserve", {"session_key": key, "step": "github.pr.open",
                                                        "payload_digest": DIGEST_A}))["effect"]   # the plugin reserved it
    broker, results, barrier = broker_principal("mizan"), [], threading.Barrier(8)

    def worker():
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        try:
            barrier.wait()
            with hq_transaction(conn, broker):
                store.mark_in_flight(conn, broker, tenant="alpha", effect_id=eff["effect_id"])
            results.append("sent")
        except store.HQError as e:
            results.append(e.code)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert sorted(results) == ["effect_not_pending"] * 7 + ["sent"]


def test_concurrent_reservations_of_one_class_with_different_payloads_execute_once(hq, hq_db):
    """R4 P2 under concurrency: the partial unique index, not only the pre-check, keeps one unresolved effect per class."""
    seed(hq)
    t, key = _bound_task(hq)
    broker, results, barrier = broker_principal("mizan"), [], threading.Barrier(6)

    def worker(i):
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        try:
            barrier.wait()
            with hq_transaction(conn, broker):
                r = store.reserve_effect(conn, broker, tenant="alpha", task_id=t["task_id"], step="daftra.invoice.create",
                                         payload_digest=f"{i:064x}", action="daftra.invoice.create")
            results.append(r["execute"])
        except store.HQError as e:
            results.append(e.code)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert results.count(True) == 1 and results.count("effect_unresolved") == 5, results
