"""Owner review point 3: no duplicate external effect on a crash or an unknown outcome.

reserve(key = sha256(agent|task|step|payload_digest)) -> pending -> [broker] in_flight -> confirm | mark_unknown | fail. A second
reserve with the same key returns the existing record (execute = False). 'unknown' and 'failed' are never retried automatically:
only reconcile(found | not_found) by the reconciler (owner) re-opens anything, and only the BROKER (executor) records outcomes and
retries (R1.2, R4 H4). UNIQUE (tenant_id, idempotency_key) guarantees at-most-once under concurrency.
"""
import threading
import time

import psycopg
import pytest

from app.hq import store
from app.hq.db import hq_transaction
from tests.hq_support import *  # noqa: F403
from tests.hq_support import (DIGEST_A, DIGEST_B, OWNER, P, agent_principal, as_principal, broker_principal, code, grant, new_task,
                              ok, seed, start)


def _ready(hq):
    seed(hq)
    t = new_task(hq)
    start(hq, t)
    return t


def _reserve(hq, t, step="daftra.invoice.create", digest=DIGEST_A, agent="mizan", **extra):
    return hq.agent(agent, f"{P}/effects/reserve", {"tenant_id": "alpha", "task_id": t["task_id"], "step": step,
                                                    "payload_digest": digest, **extra})


def _e(hq, action, eff, agent="broker", **body):
    """agent='broker' -> the BROKER principal executing for the effect's agent (mizan); 'owner'; or a gateway agent id."""
    path = f"{P}/effects/{action}"
    payload = {"tenant_id": "alpha", "effect_id": eff["effect_id"], **body}
    if agent == "owner":
        return hq.owner(path, payload)
    if agent == "broker":
        return hq.broker(eff.get("agent_id", "mizan"), path, payload)
    return hq.agent(agent, path, payload)


def test_reserve_then_confirm_and_a_second_reserve_never_executes(hq):
    t = _ready(hq)
    first = ok(_reserve(hq, t))
    assert first["execute"] is True and first["effect"]["state"] == "pending" and first["effect"]["attempt"] == 1
    assert first["effect"]["idempotency_key"] == store.effect_key("mizan", t["task_id"], "daftra.invoice.create", DIGEST_A)
    dup = ok(_reserve(hq, t))
    assert dup["execute"] is False and dup["effect"]["effect_id"] == first["effect"]["effect_id"]
    assert ok(_e(hq, "in_flight", first["effect"]))["state"] == "in_flight"
    done = ok(_e(hq, "confirm", first["effect"], effect_ref="daftra:invoice:991"))
    assert done["state"] == "confirmed"
    assert ok(_e(hq, "confirm", first["effect"], effect_ref="daftra:invoice:991"))["state"] == "confirmed"  # idempotent
    assert code(_e(hq, "confirm", first["effect"], effect_ref="daftra:invoice:992")) == "effect_not_pending"
    again = ok(_reserve(hq, t))
    assert again["execute"] is False and again["effect"]["state"] == "confirmed"
    # a different payload is a different effect (the class is resolved: the first one is confirmed)
    assert ok(_reserve(hq, t, digest=DIGEST_B))["execute"] is True
    task = ok(hq.owner(f"{P}/tasks/get", {"tenant_id": "alpha", "task_id": t["task_id"]}))
    assert task["effect_status"] == "pending"


def test_unknown_is_never_auto_retried_and_needs_reconciliation(hq):
    t = _ready(hq)
    eff = ok(_reserve(hq, t))["effect"]
    ok(_e(hq, "in_flight", eff))
    assert ok(_e(hq, "unknown", eff, error="timeout after send"))["state"] == "unknown"
    r = _e(hq, "retry", eff)
    assert r.status_code == 409 and code(r) == "effect_unknown_requires_reconcile"
    assert ok(_reserve(hq, t))["execute"] is False                     # the same request again does not execute either
    assert code(_e(hq, "fail", eff, error="x")) == "effect_not_pending"  # cannot quietly turn unknown into failed
    # neither the executing agent, nor the broker, nor an overseer is the reconciler
    assert _e(hq, "reconcile", eff, agent="mizan", result="not_found").status_code == 403
    assert code(_e(hq, "reconcile", eff, result="not_found")) == "broker_route_forbidden"
    assert _e(hq, "reconcile", eff, agent="haseen", result="not_found").status_code == 403
    rec = ok(_e(hq, "reconcile", eff, agent="owner", result="not_found"))
    assert rec["state"] == "not_found" and rec["reconcile_result"] == "not_found" and rec["reconciled_by"].startswith("owner")
    assert code(_e(hq, "retry", eff, agent="mizan")) == "effect_outcome_broker_only"   # an agent never re-opens an effect
    retry = ok(_e(hq, "retry", eff))
    assert retry["execute"] is True and retry["effect"]["state"] == "pending" and retry["effect"]["attempt"] == 2
    ok(_e(hq, "in_flight", eff))
    assert ok(_e(hq, "confirm", eff, effect_ref="daftra:invoice:7"))["state"] == "confirmed"


def test_reconcile_found_confirms_without_any_re_execution(hq):
    t = _ready(hq)
    eff = ok(_reserve(hq, t))["effect"]
    ok(_e(hq, "unknown", eff, agent="mizan", error="connection reset"))   # an agent may always say "unknown" (conservative)
    assert code(_e(hq, "reconcile", eff, agent="owner", result="found")) == "found_ref_required"
    rec = ok(_e(hq, "reconcile", eff, agent="owner", result="found", found_ref="daftra:invoice:42"))
    assert rec["state"] == "confirmed" and rec["effect_ref"] == "daftra:invoice:42"
    assert code(_e(hq, "retry", eff)) == "effect_not_retryable"


def test_definite_failure_retries_at_most_three_attempts_and_only_after_owner_reconcile(hq):
    t = _ready(hq)
    eff = ok(_reserve(hq, t))["effect"]
    assert code(_e(hq, "fail", eff, agent="mizan", error="provider said 400")) == "effect_outcome_broker_only"
    for attempt in (2, 3):
        ok(_e(hq, "in_flight", eff))
        ok(_e(hq, "fail", eff, error="provider said 400"))
        assert code(_e(hq, "retry", eff)) == "effect_requires_owner_reconcile"    # R4 P3: a reported failure is not enough
        ok(_e(hq, "reconcile", eff, agent="owner", result="not_found"))
        assert ok(_e(hq, "retry", eff))["effect"]["attempt"] == attempt
    ok(_e(hq, "fail", eff, error="provider said 400"))
    ok(_e(hq, "reconcile", eff, agent="owner", result="not_found"))
    assert code(_e(hq, "retry", eff)) == "effect_max_attempts"


def test_a_crashed_executor_leaves_pending_which_expires_to_unknown_not_to_retry(hq, owner_sql):
    t = _ready(hq)
    eff = ok(_reserve(hq, t, lease_seconds=30))["effect"]
    # the executor "crashed": nothing confirmed. Move the lease into the past.
    owner_sql.execute("UPDATE hq.effects SET lease_until = now() - interval '1 second' WHERE effect_id = %s", (eff["effect_id"],))
    again = ok(_reserve(hq, t))
    assert again["execute"] is False and again["effect"]["state"] == "unknown" and again["effect"]["last_error"] == "lease_expired"
    assert code(_e(hq, "retry", eff)) == "effect_unknown_requires_reconcile"
    # the same holds for a broker that claimed it (in_flight) and then crashed
    eff2 = ok(_reserve(hq, t, step="daftra.payment.create", lease_seconds=30))["effect"]
    ok(_e(hq, "in_flight", eff2, lease_seconds=30))
    owner_sql.execute("UPDATE hq.effects SET lease_until = now() - interval '1 second' WHERE effect_id = %s", (eff2["effect_id"],))
    assert ok(hq.owner(f"{P}/effects/sweep"))["marked_unknown"] == 1              # the owner sweep turns it unknown
    assert ok(_e(hq, "get", eff2))["state"] == "unknown"
    assert code(_e(hq, "confirm", eff2, effect_ref="daftra:payment:1")) == "effect_not_pending"   # only reconcile now
    # the owner-side sweep finds nothing more to do
    assert ok(hq.owner(f"{P}/effects/sweep"))["marked_unknown"] == 0


def test_task_cannot_leave_effect_unknown_while_an_effect_is_unreconciled(hq):
    t = _ready(hq)
    eff = ok(_reserve(hq, t))["effect"]
    tr = lambda s: hq.agent("mizan", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": s})  # noqa: E731
    ok(tr("effect_pending"))
    ok(_e(hq, "unknown", eff, error="timeout"))
    ok(tr("effect_unknown"))
    r = tr("done")
    assert r.status_code == 409 and code(r) == "unreconciled_unknown_effect"
    ok(_e(hq, "reconcile", eff, agent="owner", result="found", found_ref="daftra:invoice:5"))
    assert ok(tr("done"))["state"] == "done"


def test_the_database_enforces_key_derivation_and_transitions(hq, hq_db, owner_sql):
    t = _ready(hq)
    with pytest.raises(psycopg.errors.CheckViolation):  # a key that is not sha256(agent|task|step|digest) cannot exist
        owner_sql.execute("INSERT INTO hq.effects (tenant_id, idempotency_key, agent_id, task_id, step, action_class, payload_digest)"
                          " VALUES ('alpha', %s, 'mizan', %s, 's', 's', %s)", ("0" * 64, t["task_id"], DIGEST_A))
    pend = ok(_reserve(hq, t, step="github.pr.open"))["effect"]
    # R1.2: outcomes are the broker's, in raw SQL too (an agent's scope cannot claim, confirm or fail its own effect)
    for sets in ("state = 'in_flight'", "state = 'confirmed', effect_ref = 'x:1'", "state = 'failed', last_error = 'x'"):
        with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"UPDATE hq.effects SET {sets} WHERE effect_id = %s", (pend["effect_id"],))
    with as_principal(hq_db.runtime_dsn, broker_principal("mizan")) as conn:   # the broker's scope may
        conn.execute("UPDATE hq.effects SET state = 'in_flight' WHERE effect_id = %s", (pend["effect_id"],))
    with as_principal(hq_db.runtime_dsn, broker_principal("mizan")) as conn:   # ... but never reconciles
        conn.execute("UPDATE hq.effects SET state = 'unknown' WHERE effect_id = %s", (pend["effect_id"],))
    with as_principal(hq_db.runtime_dsn, broker_principal("mizan")) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE hq.effects SET state = 'not_found', reconcile_result = 'not_found', reconciled_by = 'broker'"
                         " WHERE effect_id = %s", (pend["effect_id"],))
    with as_principal(hq_db.runtime_dsn, broker_principal("mizan")) as conn:   # the action class is immutable
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE hq.effects SET action_class = 'other' WHERE effect_id = %s", (pend["effect_id"],))
    eff = ok(_reserve(hq, t))["effect"]
    ok(_e(hq, "unknown", eff, error="timeout"))
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:   # raw SQL as the agent's scope
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE hq.effects SET state = 'pending', attempt = attempt + 1 WHERE effect_id = %s", (eff["effect_id"],))
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # self-reconciliation is refused by the trigger too
            conn.execute("UPDATE hq.effects SET state = 'not_found', reconcile_result = 'not_found', reconciled_by = 'agent:mizan'"
                         " WHERE effect_id = %s", (eff["effect_id"],))
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # no DELETE grant: the ledger cannot be "cleaned"
            conn.execute("DELETE FROM hq.effects WHERE effect_id = %s", (eff["effect_id"],))


def test_only_td_a_executors_reserve_effects(hq, hq_db):
    t = _ready(hq)
    assert code(hq.owner(f"{P}/effects/reserve", {"tenant_id": "alpha", "task_id": t["task_id"], "step": "s",
                                                  "payload_digest": DIGEST_A})) == "owner_does_not_execute"
    assert code(_reserve(hq, t, agent="miyar")) == "session_binding_required"       # never bound to TD-A work
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as conn:          # and the store refuses it anyway
        with pytest.raises(store.HQError) as e:
            store.reserve_effect(conn, agent_principal("miyar"), tenant="alpha", task_id=t["task_id"], step="s", payload_digest=DIGEST_A)
    assert e.value.code == "oversight_has_no_execution_powers"
    assert code(hq.broker("miyar", f"{P}/effects/reserve", {"tenant_id": "alpha", "task_id": t["task_id"], "step": "s",
                                                            "payload_digest": DIGEST_A})) == "agent_not_in_gateway_domain"
    assert code(_reserve(hq, t, agent="mimar")) == "session_binding_required"       # not the assignee: cannot be bound to it
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as conn:
        with pytest.raises(store.HQError) as e:
            store.reserve_effect(conn, agent_principal("mimar"), tenant="alpha", task_id=t["task_id"], step="s", payload_digest=DIGEST_A)
    assert e.value.code == "task_not_executable_by_agent"


def test_reserve_with_approval_consumes_it_in_the_same_transaction(hq):
    t = _ready(hq)
    grant(hq, "mizan", ["daftra.invoice.create"])
    req = ok(hq.agent("mizan", f"{P}/approvals/request", {"tenant_id": "alpha", "task_id": t["task_id"],
                                                          "action": "daftra.invoice.create", "payload_digest": DIGEST_A,
                                                          "summary": {"total": "10"}}))["approval"]["request_id"]
    r = _reserve(hq, t, approval_request_id=req)
    assert r.status_code == 409 and code(r) == "approval_not_approved"
    assert ok(hq.owner(f"{P}/tasks/get", {"tenant_id": "alpha", "task_id": t["task_id"]}))["effect_status"] is None  # rolled back
    ok(hq.owner(f"{P}/approvals/decide", {"tenant_id": "alpha", "request_id": req, "decision": "approve"}))
    first = ok(_reserve(hq, t, approval_request_id=req))
    assert first["execute"] is True
    dup = ok(_reserve(hq, t, approval_request_id=req))  # a duplicate delivery neither executes nor needs a new approval
    assert dup["execute"] is False and dup["effect"]["effect_id"] == first["effect"]["effect_id"]


# ── concurrency: real concurrent transactions on separate connections ─────────────────────────────────────────────────
def test_concurrent_reservations_of_the_same_effect_execute_exactly_once(hq, hq_db, owner_sql):
    t = _ready(hq)
    n, results, barrier = 10, [], threading.Barrier(10)
    mizan = agent_principal("mizan")

    def worker():
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        try:
            barrier.wait()
            with hq_transaction(conn, mizan):
                r = store.reserve_effect(conn, mizan, tenant="alpha", task_id=t["task_id"], step="github.pr.open",
                                         payload_digest=DIGEST_A)
            results.append((r["execute"], r["effect"]["effect_id"]))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert len(results) == n and sum(1 for e, _ in results if e) == 1
    assert len({eid for _, eid in results}) == 1
    assert owner_sql.execute("SELECT count(*) FROM hq.effects WHERE step = 'github.pr.open'").fetchone()[0] == 1


def test_a_second_transaction_waits_for_the_first_and_then_gets_its_record(hq, hq_db):
    """Deterministic interleaving: T1 reserves but has not committed; T2 reserves the same key and must BLOCK on the unique index,
    then, after T1 commits, return T1's record with execute = False."""
    t = _ready(hq)
    mizan = agent_principal("mizan")
    c1, c2 = (psycopg.connect(hq_db.runtime_dsn, autocommit=True) for _ in range(2))
    out: dict = {}
    try:
        tx1 = hq_transaction(c1, mizan)
        tx1.__enter__()
        r1 = store.reserve_effect(c1, mizan, tenant="alpha", task_id=t["task_id"], step="media.generate", payload_digest=DIGEST_B)
        assert r1["execute"] is True

        def second():
            with hq_transaction(c2, mizan):
                out["r2"] = store.reserve_effect(c2, mizan, tenant="alpha", task_id=t["task_id"], step="media.generate",
                                                 payload_digest=DIGEST_B)
            out["at"] = time.monotonic()

        th = threading.Thread(target=second)
        th.start()
        time.sleep(0.5)
        assert th.is_alive(), "T2 must wait on T1's uncommitted reservation"
        committed_at = time.monotonic()
        tx1.__exit__(None, None, None)
        th.join(10)
        assert out["r2"]["execute"] is False and out["r2"]["effect"]["effect_id"] == r1["effect"]["effect_id"]
        assert out["at"] >= committed_at
    finally:
        c1.close()
        c2.close()


def test_concurrent_retries_after_not_found_execute_exactly_once(hq, hq_db):
    t = _ready(hq)
    eff = ok(_reserve(hq, t))["effect"]
    ok(_e(hq, "unknown", eff, error="timeout"))
    ok(_e(hq, "reconcile", eff, agent="owner", result="not_found"))
    mizan, results, barrier = broker_principal("mizan"), [], threading.Barrier(6)   # the broker retries (R1.2)

    def worker():
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        try:
            barrier.wait()
            with hq_transaction(conn, mizan):
                results.append(store.retry_effect(conn, mizan, tenant="alpha", effect_id=eff["effect_id"])["execute"])
        except store.HQError as e:
            results.append(e.code)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert results.count(True) == 1 and results.count("effect_not_retryable") == 5


def test_owner_principal_reads_the_ledger_across_agents(hq, hq_db):
    t = _ready(hq)
    eff = ok(_reserve(hq, t))["effect"]
    with as_principal(hq_db.runtime_dsn, OWNER) as conn:
        assert conn.execute("SELECT count(*) FROM hq.effects").fetchone()[0] == 1
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as conn:  # same tenant, other agent: not its effects
        assert conn.execute("SELECT count(*) FROM hq.effects").fetchone()[0] == 0
    assert hq.agent("mimar", f"{P}/effects/get", {"tenant_id": "alpha", "effect_id": eff["effect_id"]}).status_code == 403  # unbound
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as conn:
        with pytest.raises(store.HQError) as e:
            store.get_effect(conn, agent_principal("mimar"), tenant="alpha", effect_id=eff["effect_id"])
    assert e.value.code == "effect_not_found"
