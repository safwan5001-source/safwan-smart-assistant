"""P2 Track C, item 6: cross-task duplicate external operations (the tenant-scoped business fingerprint ledger, HQ track 0005).

The same business operation (same invoice / payment / journal) reserved in ANY other task of the same tenant, by ANY agent, or
through main's legacy broker path, is refused with 409 duplicate_business_operation while the first one is pending / in_flight /
confirmed / unknown, unless the owner created a single-use, digest-bound override. Tested over the API, the store under real
concurrency (separate connections released by a barrier), and the database guards.
"""
import threading
import time
from uuid import uuid4

import psycopg
import pytest

from app.hq import business, store
from app.hq.db import hq_transaction
from tests.hq_support import *  # noqa: F403
from tests.hq_support import (DIGEST_A, DIGEST_B, P, agent_principal, as_principal, broker_principal, code, new_task, ok, seed)

INVOICE = {"kind": "invoice", "counterparty": {"name": "شركة   الأمل للتجارة"}, "date": "2026-11-29", "currency": "sar",
           "total": "1150.00", "lines": [{"description": "Consulting", "quantity": 2, "unit_price": "500"},
                                         {"description": "VAT setup", "quantity": "1", "unit_price": 150}],
           "notes": "effect 1234 (ignored)"}
INVOICE_SAME = {"kind": "invoice", "counterparty": {"name": "شركة الامل للتجاره"}, "date": "2026-11-29T10:00:00+03:00",
                "currency": "SAR", "total": 1150.0,
                "lines": [{"description": "vat  SETUP", "quantity": 1, "unit_price": "150.000"},
                          {"description": "consulting", "quantity": "2.0", "unit_price": 500}],
                "notes": "a different note: broker effect id 9999"}


def _tasks(hq, n=2, agents=("mizan", "mimar"), tenant="alpha"):
    out = []
    for i in range(n):
        t = new_task(hq, tenant=tenant, assignee=agents[i % len(agents)], title=f"invoice task {i}")
        ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": tenant, "task_id": t["task_id"], "to_state": "in_progress"}))
        out.append(t)
    return out


def _reserve(hq, task, business, digest=DIGEST_A, via="broker", step="daftra.invoice.create", tenant="alpha"):
    body = {"tenant_id": tenant, "task_id": task["task_id"], "step": step, "payload_digest": digest,
            "action": "daftra.invoice.create", "business": business}
    fn = hq.broker if via == "broker" else hq.agent
    return fn(task["assignee"], f"{P}/effects/reserve", body)


def _legacy(hq, business, ref=None, digest=DIGEST_A, tenant="alpha"):
    return hq.broker("main", f"{P}/business/fingerprints/reserve",
                     {"tenant_id": tenant, "proposal_ref": ref or ("prop-" + uuid4().hex[:10]), "action": "daftra.invoice.create",
                      "payload_digest": digest, "business": business})


# ── the fingerprint itself ────────────────────────────────────────────────────────────────────────────────────────────────
def test_normalisation_collides_descriptions_of_one_operation_and_nothing_else():
    k, fp = business.compute(INVOICE)
    assert k == "invoice" and business.compute(INVOICE_SAME) == (k, fp)
    for change in ({"total": "1150.01"}, {"date": "2026-11-30"}, {"currency": "USD"}, {"counterparty": {"name": "شركة النور"}},
                   {"counterparty": {"id": 42}}, {"lines": INVOICE["lines"][:1]}, {"kind": "estimate"}):
        assert business.compute({**INVOICE, **change})[1] != fp, change
    pay = {"kind": "payment", "target": {"id": "INV-1001"}, "target_type": "invoice", "amount": "100.50", "date": "2026-11-29"}
    assert business.compute(pay) == business.compute({**pay, "amount": 100.5, "method": "cash", "notes": "x"})
    assert business.compute(pay)[1] != business.compute({**pay, "target": {"id": "INV-1002"}})[1]
    j = {"kind": "journal", "date": "2026-11-01", "lines": [{"account": {"id": "1100"}, "debit": 10}, {"account": {"id": "4000"}, "credit": "10.0"}]}
    assert business.compute(j) == business.compute({**j, "lines": list(reversed(j["lines"]))})
    g = {"kind": "generic", "payload": {"to": "x@example.com", "subject": "Hi", "id": 1, "request_id": "r-7", "notes": "n", "amount": 3}}
    assert business.compute(g) == business.compute({"kind": "generic", "payload": {"subject": "hi", "to": "X@example.com", "amount": 3.0}})
    # P2-R M6: business ids are kept (Daftra's client_id IS the customer): different customers never collide
    gc = {"kind": "generic", "payload": {"action": "statement.send", "client_id": 7, "amount": 3}}
    assert business.compute(gc)[1] != business.compute({**gc, "payload": {**gc["payload"], "client_id": 8}})[1]
    assert business.compute(gc) == business.compute({**gc, "payload": {**gc["payload"], "Request_ID": "x", "trace_id": "t"}})
    # a missing currency is the tenant default (SAR), not a different operation
    assert business.compute({**INVOICE, "currency": None}) == business.compute({**INVOICE, "currency": "SAR"})
    for bad in ({"kind": "invoice"}, {"kind": "nope"}, {**INVOICE, "total": "abc"}, {**INVOICE, "date": "29/11/2026"},
                {"kind": "journal", "date": "2026-11-01"}, {"kind": "generic", "payload": {}}, {**INVOICE, "currency": "riyal"}):
        with pytest.raises(business.FingerprintInvalid):
            business.compute(bad)


# ── across tasks and agents ───────────────────────────────────────────────────────────────────────────────────────────
def test_the_same_invoice_in_another_task_by_another_agent_is_refused(hq):
    seed(hq)
    t1, t2 = _tasks(hq)
    r1 = ok(_reserve(hq, t1, INVOICE))
    assert r1["execute"] is True and r1["business"]["kind"] == "invoice"
    r = _reserve(hq, t2, INVOICE_SAME, digest=DIGEST_B)          # mimar, another task, a differently written copy
    assert r.status_code == 409
    d = r.json()["detail"]
    assert d["code"] == "duplicate_business_operation" and d["blocking_state"] == "pending" and d["blocking_source"] == "effect"
    assert d["blocking_task_id"] == t1["task_id"] and d["fingerprint"] == r1["business"]["fingerprint"]
    # the plugin (gateway principal) path is covered by the same rule
    assert code(_reserve(hq, t2, INVOICE, via="gateway", step="invoice.create")) == "duplicate_business_operation"
    # a different invoice in the same task is fine
    assert ok(_reserve(hq, t2, {**INVOICE, "total": "99"}, digest=DIGEST_B))["execute"] is True


def test_tenant_scope_another_tenant_may_issue_the_same_invoice(hq):
    seed(hq)
    t1, = _tasks(hq, 1)
    t_beta, = _tasks(hq, 1, agents=("rawaj",), tenant="beta")
    ok(_reserve(hq, t1, INVOICE))
    assert ok(_reserve(hq, t_beta, INVOICE, tenant="beta"))["execute"] is True


@pytest.mark.parametrize("outcome,blocks", [("confirm", True), ("unknown", True), ("in_flight", True), ("fail", False)])
def test_which_effect_states_block(hq, outcome, blocks):
    seed(hq)
    t1, t2 = _tasks(hq)
    eff = ok(_reserve(hq, t1, INVOICE))["effect"]
    ref = {"tenant_id": "alpha", "effect_id": eff["effect_id"], "session_key": hq.keys[("mizan", "alpha", t1["task_id"])]}
    if outcome in ("confirm", "fail", "in_flight"):
        ok(hq.broker("mizan", f"{P}/effects/in_flight", ref))
    if outcome == "confirm":
        ok(hq.broker("mizan", f"{P}/effects/confirm", {**ref, "effect_ref": "daftra:invoice:77"}))
    elif outcome == "fail":
        ok(hq.broker("mizan", f"{P}/effects/fail", {**ref, "error": "provider refused: validation"}))
    elif outcome == "unknown":
        ok(hq.broker("mizan", f"{P}/effects/unknown", {**ref, "error": "timeout after send"}))
    r = _reserve(hq, t2, INVOICE)
    assert (r.status_code == 409) is blocks, r.text


def test_the_window_bounds_the_rule(hq, owner_sql):
    seed(hq)
    t1, t2 = _tasks(hq)
    ok(_reserve(hq, t1, INVOICE))
    owner_sql.execute("UPDATE hq.limits SET value = 1 WHERE name = 'business_fp_window_seconds_invoice'")
    time.sleep(1.2)
    assert ok(_reserve(hq, t2, INVOICE))["execute"] is True


def test_owner_override_is_single_use_and_digest_bound(hq, owner_sql):
    seed(hq)
    t1, t2, t3 = _tasks(hq, 3)
    fp = ok(_reserve(hq, t1, INVOICE))["business"]["fingerprint"]
    body = {"tenant_id": "alpha", "kind": "invoice", "fingerprint": fp, "payload_digest": DIGEST_B, "reason": "two real invoices"}
    assert code(hq.agent("main", f"{P}/business/overrides", body)) == "owner_only"
    ov = ok(hq.owner(f"{P}/business/overrides", body))
    assert code(_reserve(hq, t2, INVOICE, digest=DIGEST_A)) == "duplicate_business_operation"     # other digest: not covered
    r2 = ok(_reserve(hq, t2, INVOICE, digest=DIGEST_B))
    assert r2["execute"] is True and r2["business"]["override_id"] == ov["override_id"]
    assert code(_reserve(hq, t3, INVOICE, digest=DIGEST_B)) == "duplicate_business_operation"     # used up
    used = owner_sql.execute("SELECT used_at IS NOT NULL, used_by FROM hq.business_overrides").fetchall()
    assert used == [(True, "broker:mimar")]
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql.execute("UPDATE hq.business_overrides SET used_at = NULL, used_by = NULL")
    # a task-bound override only applies to that task
    ov2 = ok(hq.owner(f"{P}/business/overrides", {**body, "payload_digest": "c" * 64, "task_id": t2["task_id"]}))
    assert code(_reserve(hq, t3, INVOICE, digest="c" * 64)) == "duplicate_business_operation"
    assert ov2["task_id"] == t2["task_id"]


def test_retry_after_not_found_rechecks_the_fingerprint(hq):
    seed(hq)
    t1, t2 = _tasks(hq)
    eff = ok(_reserve(hq, t1, INVOICE))["effect"]
    ref = {"tenant_id": "alpha", "effect_id": eff["effect_id"], "session_key": hq.keys[("mizan", "alpha", t1["task_id"])]}
    ok(hq.broker("mizan", f"{P}/effects/unknown", {**ref, "error": "timeout"}))
    ok(hq.owner(f"{P}/effects/reconcile", {"tenant_id": "alpha", "effect_id": eff["effect_id"], "result": "not_found"}))
    ok(_reserve(hq, t2, INVOICE))                        # not_found does not block: t2 does the invoice
    assert code(hq.broker("mizan", f"{P}/effects/retry", ref)) == "duplicate_business_operation"


# ── main's legacy broker path ───────────────────────────────────────────────────────────────────────────────────────
def test_legacy_proposal_and_hq_task_block_each_other(hq):
    seed(hq)
    t1, t2 = _tasks(hq)
    leg = ok(_legacy(hq, INVOICE, ref="daftra-prop-1"))
    assert leg["reserved"] is True and leg["fingerprint"]["state"] == "reserved" and leg["fingerprint"]["agent_id"] == "main"
    assert ok(_legacy(hq, INVOICE, ref="daftra-prop-1"))["replay"] is True           # idempotent per proposal
    assert code(_legacy(hq, {**INVOICE, "total": 1}, ref="daftra-prop-1")) == "proposal_ref_reused_with_different_operation"
    d = _reserve(hq, t1, INVOICE).json()["detail"]
    assert d["code"] == "duplicate_business_operation" and d["blocking_source"] == "legacy" and d["blocking_state"] == "reserved"
    # the broker records a definite failure: released, no longer blocking
    ok(hq.broker("main", f"{P}/business/fingerprints/resolve", {"tenant_id": "alpha", "fingerprint_id": leg["fingerprint"]["fingerprint_id"],
                                                                   "outcome": "failed"}))
    ok(_reserve(hq, t1, INVOICE))
    # and the other way round: the HQ effect now blocks a new legacy proposal and a second task
    assert code(_legacy(hq, INVOICE_SAME)) == "duplicate_business_operation"
    assert code(_reserve(hq, t2, INVOICE)) == "duplicate_business_operation"
    assert ok(hq.broker("main", f"{P}/business/fingerprints/check", {"tenant_id": "alpha", "business": INVOICE}))["duplicate"] is True


def test_legacy_unknown_is_resolved_by_the_owner_only(hq, hq_db, owner_sql):
    seed(hq)
    leg = ok(_legacy(hq, INVOICE))["fingerprint"]
    rb = {"tenant_id": "alpha", "fingerprint_id": leg["fingerprint_id"]}
    assert ok(hq.broker("main", f"{P}/business/fingerprints/resolve", {**rb, "outcome": "unknown"}))["state"] == "unknown"
    assert code(hq.broker("main", f"{P}/business/fingerprints/resolve", {**rb, "outcome": "failed"})) \
        == "fingerprint_requires_owner_reconcile"
    assert code(hq.agent("main", f"{P}/business/fingerprints/resolve", {**rb, "outcome": "failed"})) \
        == "legacy_outcome_broker_or_owner_only"
    # the database guard: an agent principal cannot move a legacy row; the broker cannot leave `unknown`
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        assert c.execute("UPDATE hq.business_fingerprints SET state = 'released'").rowcount == 0   # RLS: broker / owner only
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with as_principal(hq_db.runtime_dsn, broker_principal("main")) as c:
            c.execute("UPDATE hq.business_fingerprints SET state = 'released'")
    assert ok(hq.owner(f"{P}/business/fingerprints/resolve", {**rb, "outcome": "confirmed", "effect_ref": "daftra:inv:5"}))["state"] \
        == "confirmed"
    rows = ok(hq.owner(f"{P}/business/fingerprints/list", {"tenant_id": "alpha"}))["fingerprints"]
    assert [(r["source"], r["effective_state"]) for r in rows] == [("legacy", "confirmed")]
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("DELETE FROM hq.business_fingerprints")                            # never deleted, by anyone


def test_who_may_use_the_legacy_path(hq):
    seed(hq)
    t1, = _tasks(hq, 1)
    body = {"tenant_id": "alpha", "proposal_ref": "p-1", "action": "daftra.invoice.create", "payload_digest": DIGEST_A,
            "business": INVOICE}
    assert code(hq.agent("main", f"{P}/business/fingerprints/reserve", body)) == "effect_outcome_broker_only"
    assert hq.agent("miyar", f"{P}/business/fingerprints/reserve", body).status_code == 403
    assert code(hq.owner(f"{P}/business/fingerprints/reserve", body)) == "effect_outcome_broker_only"
    assert code(hq.broker("mizan", f"{P}/business/fingerprints/reserve", body)) == "session_binding_required"
    assert code(hq.broker("main", f"{P}/business/fingerprints/reserve", {**body, "business": {"kind": "invoice"}})) \
        == "business_fingerprint_invalid"
    assert code(_reserve(hq, t1, {"kind": "payment"})) == "business_fingerprint_invalid"


# ── concurrency: across tasks, across agents, and the legacy path ─────────────────────────────────────────────────────
def _hammer(hq_db, jobs):
    results, barrier = [None] * len(jobs), threading.Barrier(len(jobs))

    def worker(i, principal, fn):
        conn = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
        try:
            barrier.wait()
            with hq_transaction(conn, principal):
                results[i] = ("ok", fn(conn, principal))
        except store.HQError as e:
            results[i] = (e.code, None)
        except Exception as e:  # noqa: BLE001
            results[i] = (type(e).__name__, str(e))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i, p, f)) for i, (p, f) in enumerate(jobs)]
    [th.start() for th in threads]
    [th.join(60) for th in threads]
    return results


def _effect_job(task, biz_desc, digest):
    def fn(conn, p):
        return store.reserve_effect(conn, p, tenant="alpha", task_id=task["task_id"], step="daftra.invoice.create",
                                    payload_digest=digest, action="daftra.invoice.create", business=biz_desc)
    return broker_principal(task["assignee"]), fn


def _legacy_job(ref, biz_desc):
    def fn(conn, p):
        return business.legacy_reserve(conn, p, tenant="alpha", proposal_ref=ref, action="daftra.invoice.create",
                                       payload_digest=DIGEST_A, business=biz_desc)
    return broker_principal("main"), fn


def test_concurrent_reservations_across_12_tasks_and_two_agents_execute_once(hq, hq_db, owner_sql):
    seed(hq)
    for rnd in range(3):
        desc = {**INVOICE, "total": str(1000 + rnd)}
        tasks = _tasks(hq, 12)
        results = _hammer(hq_db, [_effect_job(t, desc if i % 2 else {**desc, "notes": f"copy {i}"}, f"{i:064x}")
                                  for i, t in enumerate(tasks)])
        oks = [r for r in results if r[0] == "ok"]
        assert len(oks) == 1 and oks[0][1]["execute"] is True, results
        assert sorted({r[0] for r in results} - {"ok"}) == ["duplicate_business_operation"], results
        _, fp = business.compute(desc)
        assert owner_sql.execute("SELECT count(*) FROM hq.business_fingerprints WHERE fingerprint = %s", (fp,)).fetchone()[0] == 1


def test_concurrent_legacy_proposals_and_hq_effects_execute_once(hq, hq_db, owner_sql):
    seed(hq)
    for rnd in range(3):
        desc = {**INVOICE, "total": str(2000 + rnd)}
        tasks = _tasks(hq, 6)
        jobs = [_effect_job(t, desc, f"{i:064x}") for i, t in enumerate(tasks)]
        jobs += [_legacy_job(f"legacy-{rnd}-{i}", desc) for i in range(6)]
        results = _hammer(hq_db, jobs)
        oks = [r for r in results if r[0] == "ok"]
        assert len(oks) == 1, results
        assert sorted({r[0] for r in results} - {"ok"}) == ["duplicate_business_operation"], results
        _, fp = business.compute(desc)
        assert owner_sql.execute("SELECT count(*) FROM hq.business_fingerprints WHERE fingerprint = %s", (fp,)).fetchone()[0] == 1
