"""R1.3 final fixes for the re-verification R5 (BASHT_HQ_Lab/reports/R5_reverification.md):

  * N1: concurrent IDENTICAL reservations all get the idempotent replay (exactly one executes), never 409 effect_unresolved.
        reserve_effect serialises each (tenant, task, action class) on a transaction-scoped advisory lock before its
        idempotency-key lookup, and re-checks the key on the class pre-check and on a class-index conflict.
  * N2: a BROKER reserve without `action` is refused (422 action_required); its class never falls back to the step name.
  * L5: an overseer's evidence / remediation request leaves `proposed` only by an OWNER decision; main cannot accept, start,
        assign or cancel it, in the API and in the database (migrations_hq/0004 tasks_oversight_guard + tasks_insert).
"""
import threading
from uuid import uuid4

import psycopg
import pytest

from app.hq import store
from app.hq.db import hq_transaction
from tests.hq_support import *  # noqa: F403
from tests.hq_support import (
    DIGEST_A,
    DIGEST_B,
    P,
    agent_principal,
    as_principal,
    bind,
    broker_principal,
    code,
    new_task,
    ok,
    seed,
    session_for,
    start,
)


def _ready(hq, agent="mizan"):
    seed(hq)
    t = new_task(hq, assignee=agent)
    start(hq, t)
    return t


def _hammer(hq_db, principal, task_id, *, n, step, digest=DIGEST_A, action=None):
    """n threads released together by a barrier, each on its own connection and transaction, reserving the same effect."""
    results, barrier = [], threading.Barrier(n)

    def worker():
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        try:
            barrier.wait()
            with hq_transaction(conn, principal):
                r = store.reserve_effect(conn, principal, tenant="alpha", task_id=task_id, step=step, payload_digest=digest,
                                         action=action)
            results.append((r["execute"], r["effect"]["effect_id"]))
        except store.HQError as e:
            results.append((e.code, None))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    [th.start() for th in threads]
    [th.join(60) for th in threads]
    return results


# ── N1 ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_N1_25_concurrent_identical_reservations_all_replay_and_one_executes(hq, hq_db, owner_sql):
    t = _ready(hq)
    for rnd in range(4):   # several rounds on fresh classes, 25 contenders each
        step = f"github.pr.open{'.x' * rnd}"
        results = _hammer(hq_db, agent_principal("mizan"), t["task_id"], n=25, step=step)
        assert len(results) == 25, results
        assert [r for r, _ in results if r not in (True, False)] == [], results       # no 409 effect_unresolved, no error
        assert sum(1 for r, _ in results if r is True) == 1, results
        assert len({eid for _, eid in results}) == 1
        assert owner_sql.execute("SELECT count(*) FROM hq.effects WHERE step = %s", (step,)).fetchone()[0] == 1


def test_N1_25_concurrent_identical_broker_reservations_with_an_action(hq, hq_db, owner_sql):
    t = _ready(hq)
    bind(hq, t)
    results = _hammer(hq_db, broker_principal("mizan"), t["task_id"], n=25, step="daftra.invoice.create",
                      action="daftra.invoice.create")
    assert [r for r, _ in results if r not in (True, False)] == [], results
    assert sum(1 for r, _ in results if r is True) == 1 and len({eid for _, eid in results}) == 1
    assert owner_sql.execute("SELECT count(*) FROM hq.effects WHERE action_class = 'daftra.invoice.create'").fetchone()[0] == 1


def test_N1_identical_replay_wins_over_the_class_rule_while_a_different_payload_is_refused(hq, hq_db):
    """Mixed contention on one class: the identical requests replay, the different payloads are refused, one executes."""
    t = _ready(hq)
    mizan, results, barrier = agent_principal("mizan"), [], threading.Barrier(20)

    def worker(i):
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        digest = DIGEST_A if i % 2 == 0 else f"{i:064x}"
        try:
            barrier.wait()
            with hq_transaction(conn, mizan):
                r = store.reserve_effect(conn, mizan, tenant="alpha", task_id=t["task_id"], step="pay_bill", payload_digest=digest)
            results.append((digest == DIGEST_A, r["execute"], r["effect"]["payload_digest"]))
        except store.HQError as e:
            results.append((digest == DIGEST_A, e.code, None))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    [th.start() for th in threads]
    [th.join(60) for th in threads]
    assert len(results) == 20
    assert sum(1 for _, r, _ in results if r is True) == 1
    winner = next(d for _, r, d in results if r is True)
    for identical, r, d in results:
        if r is True:
            continue
        if identical and winner == DIGEST_A:
            assert r is False and d == DIGEST_A, results          # the identical request replays the winner's record
        else:
            assert r == "effect_unresolved", results               # another payload of the class is refused


# ── N2 ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_N2_broker_reserve_without_action_is_refused_and_never_derives_the_class_from_the_step(hq, hq_db, owner_sql):
    t = _ready(hq)
    key = bind(hq, t)
    body = {"session_key": key, "step": "create_invoice", "payload_digest": DIGEST_A}
    r = hq.broker("mizan", f"{P}/effects/reserve", body)
    assert r.status_code == 422 and code(r) == "action_required"
    assert owner_sql.execute("SELECT count(*) FROM hq.effects").fetchone()[0] == 0
    with as_principal(hq_db.runtime_dsn, broker_principal("mizan")) as conn:     # the store refuses it too
        for action in (None, ""):
            with pytest.raises(store.HQError) as e:
                store.reserve_effect(conn, broker_principal("mizan"), tenant="alpha", task_id=t["task_id"], step="create_invoice",
                                     payload_digest=DIGEST_A, action=action)
            assert (e.value.status, e.value.code) == (422, "action_required")
    # with the route-derived action the class is the action, whatever the step is called
    eff = ok(hq.broker("mizan", f"{P}/effects/reserve", {**body, "step": "create_invoice_2", "action": "daftra.invoice.create"}))
    assert eff["execute"] is True and eff["effect"]["action_class"] == "daftra.invoice.create"
    # R5 probe V2: while daftra.invoice.create is unresolved, a step-only broker reserve can no longer slip past the class rule
    r = hq.broker("mizan", f"{P}/effects/reserve", {**body, "payload_digest": DIGEST_B})
    assert r.status_code == 422 and code(r) == "action_required"
    r = hq.broker("mizan", f"{P}/effects/reserve", {**body, "payload_digest": DIGEST_B, "action": "daftra.invoice.create"})
    assert r.status_code == 409 and code(r) == "effect_unresolved"


# ── L5 ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _request(hq, by="haseen", kind="remediation_request", assignee="mimar"):
    return ok(hq.agent(by, f"{P}/tasks", {"tenant_id": "alpha", "title": "rotate keys", "assignee": assignee, "kind": kind,
                                          "idempotency_key": "k-" + uuid4().hex}))["task"]


def _tr(hq, who, t, to_state, **extra):
    body = {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": to_state, **extra}
    return hq.owner(f"{P}/tasks/transition", body) if who == "owner" else hq.agent(who, f"{P}/tasks/transition", body)


def _raw(hq_db, agent, sql, params):
    with as_principal(hq_db.runtime_dsn, agent_principal(agent)) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql, params)


def test_L5_only_the_owner_moves_an_oversight_request_out_of_proposed(hq, hq_db, owner_sql):
    seed(hq)
    for kind in ("remediation_request", "evidence_request"):
        t = _request(hq, kind=kind)
        assert (t["state"], t["kind"], t["assignee"]) == ("proposed", kind, "mimar")
        for to in ("assigned", "queued", "cancelled"):     # main can neither accept, queue nor cancel it
            r = _tr(hq, "main", t, to)
            assert r.status_code == 403 and code(r) == "oversight_request_needs_owner_decision", (kind, to)
        r = _tr(hq, "main", t, "assigned", assignee="main")
        assert r.status_code == 403 and code(r) == "oversight_request_needs_owner_decision"
        assert _tr(hq, "mimar", t, "assigned").status_code == 404    # nor the proposed assignee (round 4: its session to a proposed task is not live)
        assert _tr(hq, "haseen", t, "assigned").status_code == 403   # nor the overseer
        # the database refuses the same for main in raw SQL (state, and assignee)
        _raw(hq_db, "main", "UPDATE hq.tasks SET state = 'assigned' WHERE tenant_id = 'alpha' AND task_id = %s", (t["task_id"],))
        _raw(hq_db, "main", "UPDATE hq.tasks SET assignee = 'mizan' WHERE tenant_id = 'alpha' AND task_id = %s", (t["task_id"],))
        assert owner_sql.execute("SELECT state, assignee FROM hq.tasks WHERE task_id = %s", (t["task_id"],)).fetchone() \
            == ("proposed", "mimar")
    # the owner may decline one
    t = _request(hq)
    assert ok(_tr(hq, "owner", t, "cancelled"))["state"] == "cancelled"


def test_L5_V9_main_cannot_get_an_overseer_request_executed_but_the_owners_decision_can(hq, hq_db):
    seed(hq)
    t = _request(hq)
    # R5 probe V9 was: main accepts (200), main starts (200), mimar's broker reserve -> execute:true
    assert code(_tr(hq, "main", t, "assigned")) == "oversight_request_needs_owner_decision"
    with as_principal(hq_db.runtime_dsn, broker_principal("mimar")) as conn:
        with pytest.raises(store.HQError) as e:
            store.reserve_effect(conn, broker_principal("mimar"), tenant="alpha", task_id=t["task_id"], step="s",
                                 payload_digest=DIGEST_A, action="github.pr.open")
    assert e.value.code == "task_not_executable_by_agent"
    # the owner accepts it for mimar; main still has no coordinator powers over it: it cannot start, reassign or cancel it
    assert ok(_tr(hq, "owner", t, "assigned"))["state"] == "assigned"
    assert code(_tr(hq, "main", t, "in_progress")) == "not_assignee"
    assert code(_tr(hq, "main", t, "cancelled")) == "not_assignee"
    assert code(_tr(hq, "main", t, "in_progress", assignee="main")) == "oversight_request_assignment_owner_only"
    _raw(hq_db, "main", "UPDATE hq.tasks SET state = 'in_progress' WHERE tenant_id = 'alpha' AND task_id = %s", (t["task_id"],))
    _raw(hq_db, "main", "UPDATE hq.tasks SET assignee = 'main' WHERE tenant_id = 'alpha' AND task_id = %s", (t["task_id"],))
    # its assignee works it (the owner's decision), and only then can the broker execute for it
    assert ok(_tr(hq, "mimar", t, "in_progress"))["state"] == "in_progress"
    key = bind(hq, t)
    r = ok(hq.broker("mimar", f"{P}/effects/reserve", {"session_key": key, "step": "s", "payload_digest": DIGEST_A,
                                                       "action": "github.pr.open"}))
    assert r["execute"] is True
    # the assignee moves it on as usual
    assert ok(_tr(hq, "mimar", t, "review"))["state"] == "review"


def test_L5_td_a_agents_cannot_mint_oversight_request_kinds(hq, hq_db):
    seed(hq)
    for agent in ("main", "mizan"):
        body = {"title": "x", "kind": "remediation_request", "assignee": "mimar", "idempotency_key": "k-" + uuid4().hex}
        body.update({"tenant_id": "alpha"} if agent == "main" else {"session_key": session_for(hq, agent)})
        r = hq.agent(agent, f"{P}/tasks", body)
        assert r.status_code == 403 and code(r) == "task_kind_forbidden", agent
        _raw(hq_db, agent, "INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state, kind)"
                           " VALUES ('alpha', 'x', %s, %s, 'proposed', 'evidence_request')", (f"agent:{agent}", "k-" + uuid4().hex))
    # work is unchanged: main still accepts an ordinary proposal of a TD-A agent
    w = ok(hq.agent("main", f"{P}/tasks", {"tenant_id": "alpha", "title": "w", "assignee": "mizan",
                                          "idempotency_key": "k-" + uuid4().hex}))["task"]
    assert (w["kind"], w["state"]) == ("work", "assigned")
    # the owner may create a request kind itself (it is the deciding party)
    o = ok(hq.owner(f"{P}/tasks", {"tenant_id": "alpha", "title": "o", "kind": "evidence_request", "assignee": "mimar",
                                   "idempotency_key": "k-" + uuid4().hex}))["task"]
    assert (o["kind"], o["state"]) == ("evidence_request", "assigned")
