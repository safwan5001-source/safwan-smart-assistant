"""Phase 4 (HQ track 0011): the dispatcher's own service identity (M9), BASHT's administrative tasking of the oversight agents
with their judgment kept independent, and the visual identity asset registry (track V2). Real API, real Postgres, no model."""
import time
import uuid

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import (BROKER_SECRET, DISPATCHER, DISPATCHER_SECRET, OWNER, P, agent_principal, as_principal, bind, code,
                              new_task, ok, seed)

HOOK_TDA = ("HQ_HOOKS_URL_TDA", "http://127.0.0.1:9/hooks/agent")
HOOK_TDB = ("HQ_HOOKS_URL_TDB", "http://127.0.0.1:9/hooks/agent-b")


@pytest.fixture
def sender(monkeypatch):
    from app.hq import dispatch

    sent = []
    monkeypatch.setattr(dispatch, "SENDER", lambda url, token, body: (sent.append((url, token, body)) or (200, "")))
    for k, v in (HOOK_TDA, HOOK_TDB):
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDA", "lab-hooks-token-tda-0123456789abcdef")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDB", "lab-hooks-token-tdb-0123456789abcdef")
    return sent


def _delegate(hq, assignee="mizan", kind=None, who="main", **kw):
    body = {"tenant_id": "alpha", "title": kw.pop("title", "Reconcile Q4 receivables"), "assignee": assignee,
            "brief": kw.pop("brief", "Match payments to invoices for Q4; list gaps."), "idempotency_key": "dlg-" + uuid.uuid4().hex[:12],
            **kw}
    if kind:
        body["kind"] = kind
    return hq.owner(f"{P}/tasks/delegate", body) if who == "owner" else hq.agent(who, f"{P}/tasks/delegate", body, auto_session=False)


# ── M9: the dispatcher identity ───────────────────────────────────────────────────────────────────────────────────────────
def test_m9_dispatcher_wakes_with_its_own_key_and_binds_as_dispatcher(hq, sender, owner_sql):
    seed(hq)
    task = ok(_delegate(hq))["task"]
    res = ok(hq.dispatcher(f"{P}/tasks/dispatch", {}))["results"]
    assert [r["status"] for r in res] == ["woken"], [r["reason"] for r in res]
    url, token, body = sender[-1]
    assert body["agentId"] == "mizan" and body["sessionKey"].startswith("hook:hq:") and url == HOOK_TDA[1]
    b = owner_sql.execute("SELECT bound_by, gateway FROM hq.session_bindings WHERE task_id = %s", (task["task_id"],)).fetchone()
    assert b == ("dispatcher", "TD-A")
    a = owner_sql.execute("SELECT actor, gateway FROM hq.audit_events WHERE action = 'task.dispatch' ORDER BY seq DESC LIMIT 1").fetchone()
    assert a == ("dispatcher", "DISPATCHER")
    assert ok(hq.dispatcher(f"{P}/tasks/dispatch", {}))["processed"] == 0               # never woken twice


def test_m9_dispatcher_is_refused_on_every_other_route_before_body_validation(hq):
    from app.hq.auth import DISPATCHER_ROUTES
    from app.hq.router import router as hq_router

    seed(hq)
    names = {getattr(r, "endpoint").__name__ for r in hq_router.routes if hasattr(r, "endpoint")}
    assert DISPATCHER_ROUTES == {"hq_task_dispatch"} and DISPATCHER_ROUTES <= names
    refused = 0
    for route in hq_router.routes:
        if route.endpoint.__name__ in DISPATCHER_ROUTES:
            continue
        method = sorted(route.methods)[0]
        r = hq.dispatcher(route.path, None if method == "GET" else {"garbage": True}, method=method)
        assert r.status_code == 403 and code(r) == "dispatcher_route_forbidden", (route.path, r.status_code, r.text)
        refused += 1
    assert refused == len(hq_router.routes) - 1 >= 60


def test_m9_dispatcher_key_signature_header_and_replay_rules(hq, monkeypatch):
    seed(hq)
    # wrong key, another principal's key, a forged agent header: one indistinguishable 401
    assert hq.dispatcher(f"{P}/tasks/dispatch", {}, secret="x" * 48).status_code == 401
    assert hq.dispatcher(f"{P}/tasks/dispatch", {}, secret=BROKER_SECRET).status_code == 401
    assert hq.dispatcher(f"{P}/tasks/dispatch", {}, agent="main").status_code == 401
    # a broker or gateway signature cannot pose as the dispatcher, and no gateway may assert the dispatcher as an agent
    r = hq.agent("dispatcher", f"{P}/tasks/dispatch", {}, gw="TD-A", auto_session=False)
    assert r.status_code == 403 and code(r) == "agent_not_in_gateway_domain"
    # single-use nonce
    nonce, ts = "n" * 30, int(time.time())
    assert hq.dispatcher(f"{P}/tasks/dispatch", {}, nonce=nonce, ts=ts).status_code == 200
    assert hq.dispatcher(f"{P}/tasks/dispatch", {}, nonce=nonce, ts=ts).status_code == 401
    # fail closed: missing, short, or shared with another principal's key
    monkeypatch.delenv("HQ_DISPATCHER_SECRET")
    r = hq.dispatcher(f"{P}/tasks/dispatch", {})
    assert r.status_code == 503 and code(r) == "hq_dispatcher_unconfigured"
    monkeypatch.setenv("HQ_DISPATCHER_SECRET", "short")
    assert hq.dispatcher(f"{P}/tasks/dispatch", {}, secret="short").status_code == 503
    monkeypatch.setenv("HQ_DISPATCHER_SECRET", BROKER_SECRET)
    assert hq.dispatcher(f"{P}/tasks/dispatch", {}, secret=BROKER_SECRET).status_code == 503
    monkeypatch.setenv("HQ_DISPATCHER_SECRET", DISPATCHER_SECRET)
    # the dispatcher key does not open the broker or gateway paths either
    assert hq.broker("mizan", f"{P}/preflight", {"tenant_id": "alpha"}, secret=DISPATCHER_SECRET, auto_session=False).status_code == 401


def test_m9_dispatcher_sql_principal_has_only_its_narrow_powers(hq, hq_db, owner_sql, sender):
    seed(hq)
    pending = ok(_delegate(hq))["task"]
    other = new_task(hq, assignee="mimar", title="not delegated")                 # a task with NO dispatch row
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        # it sees the queue and the tasks it names, nothing else of the tenant
        assert c.execute("SELECT count(*) FROM hq.task_dispatches").fetchone()[0] == 1
        ids = {str(r[0]) for r in c.execute("SELECT task_id FROM hq.tasks").fetchall()}
        assert ids == {pending["task_id"]}
        for table in ("tenants", "agent_tenant_access", "grants", "approvals", "effects", "audit_events", "oversight_holds",
                      "oversight_alerts", "task_reports", "task_events", "session_bindings", "visual_assets", "quota_signals"):
            assert c.execute(f"SELECT count(*) FROM hq.{table}").fetchone()[0] == 0, table
        assert c.execute("SELECT count(*) FROM hq.agents").fetchone()[0] >= 7
    # it cannot create, move or cancel tasks, decide, hold, or change quota
    for sql, args in [
        ("INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state) VALUES ('alpha', 'x', 'owner', 'k-dispatcher-1', 'queued')", ()),
        ("UPDATE hq.tasks SET state = 'cancelled' WHERE task_id = %s", (pending["task_id"],)),
        ("SELECT * FROM hq.quota_apply_signal('P1', 'ok', NULL, 'x', 'dispatcher', false)", ()),
        ("SELECT hq.preflight('mimar', 'alpha', %s)", (other["task_id"],)),
        ("SELECT * FROM hq.bind_session('mimar', 'hook:hq:dsp-1', 'alpha', %s, NULL)", (other["task_id"],)),
        ("INSERT INTO hq.task_dispatches (tenant_id, task_id, agent_id, brief, requested_by) VALUES ('alpha', %s, 'mimar', 'x', 'owner')",
         (other["task_id"],)),
    ]:
        with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
            try:
                cur = c.execute(sql, args)
                assert cur.rowcount == 0, sql                      # RLS: an UPDATE it cannot see touches nothing
            except (psycopg.errors.InsufficientPrivilege, psycopg.errors.CheckViolation, psycopg.errors.RaiseException) as exc:
                assert exc is not None
    st = owner_sql.execute("SELECT state FROM hq.tasks WHERE task_id = %s", (pending["task_id"],)).fetchone()[0]
    assert st == "assigned"
    # it binds only for a PENDING dispatch to exactly that agent
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT * FROM hq.bind_session('mimar', 'hook:hq:dsp-2', 'alpha', %s, NULL)", (pending["task_id"],))
    # ... and only with the dispatch's own (nonce) key (round 4, migrations_hq/0017)
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT * FROM hq.bind_session('mizan', 'hook:hq:dsp-3', 'alpha', %s, NULL)", (pending["task_id"],))
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        dkey = c.execute("SELECT hq.dispatch_session_key('alpha', %s)", (pending["task_id"],)).fetchone()[0]
        assert c.execute("SELECT created FROM hq.bind_session('mizan', %s, 'alpha', %s, NULL)",
                         (dkey, pending["task_id"])).fetchone()[0] is True
    # the quota route it uses is read-only for it: no state transition, no signal row
    before = owner_sql.execute("SELECT count(*) FROM hq.quota_signals").fetchone()[0]
    ok(hq.dispatcher(f"{P}/tasks/dispatch", {}))
    assert owner_sql.execute("SELECT count(*) FROM hq.quota_signals").fetchone()[0] == before


def test_m9_owner_dispatch_still_works_and_agents_still_cannot_dispatch(hq, sender):
    seed(hq)
    ok(_delegate(hq))
    assert code(hq.agent("main", f"{P}/tasks/dispatch", {}, auto_session=False)) == "owner_only"
    assert ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"][0]["status"] == "woken"


# ── BASHT assigns audits to the oversight agents; their judgment stays independent ──────────────────────────────────────────
def test_audit_request_assigned_by_basht_worked_and_closed_only_by_the_overseer(hq, hq_db, owner_sql, sender):
    seed(hq)
    target = ok(_delegate(hq))["task"]                                            # mizan's work, the subject of the audit
    r = ok(_delegate(hq, assignee="miyar", kind="audit_request", title="Audit Q4 receivables reconciliation",
                     brief="Sample 10 invoices; verify payment matching and evidence.", parent_task_id=target["task_id"]))
    audit_task = r["task"]
    assert audit_task["kind"] == "audit_request" and audit_task["state"] == "assigned" and audit_task["assignee"] == "miyar"
    # kind rules: an audit goes only to an overseer; ordinary work still never goes to an overseer; specialists cannot audit-task
    assert code(_delegate(hq, assignee="mizan", kind="audit_request")) == "audit_request_goes_to_oversight"
    assert code(_delegate(hq, assignee="haseen")) == "not_delegable_by_main"
    r = hq.agent("mizan", f"{P}/tasks", {"tenant_id": "alpha", "title": "x", "assignee": "miyar", "kind": "audit_request",
                                          "idempotency_key": "k-" + uuid.uuid4().hex[:12]})
    assert r.status_code in (403, 422)                       # /tasks never takes audit_request; specialists never create one
    # the dispatcher wakes miyar on the TD-B gateway, with the audit framing
    woke = [x for x in ok(hq.dispatcher(f"{P}/tasks/dispatch", {}))["results"] if x["agent_id"] == "miyar"]
    assert woke and woke[0]["status"] == "woken"
    url, _, body = [s for s in sender if s[2]["agentId"] == "miyar"][-1]
    assert url == HOOK_TDB[1] and "the judgment is yours alone" in body["message"]
    sk = body["sessionKey"]
    # BASHT cannot cancel, close, block or reassign it — API and database
    for to in ("cancelled", "done", "blocked"):
        assert code(hq.agent("main", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": audit_task["task_id"], "to_state": to},
                             auto_session=False)) == "audit_request_assignee_only"
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE hq.tasks SET state = 'cancelled' WHERE task_id = %s", (audit_task["task_id"],))
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE hq.tasks SET assignee = 'haseen' WHERE task_id = %s", (audit_task["task_id"],))
    # another overseer cannot work it either
    assert code(hq.agent("haseen", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": audit_task["task_id"],
                                                             "to_state": "in_progress"}, auto_session=False)) is not None
    # miyar works it from its bound session, reports (append-only), and closes it itself
    ok(hq.agent("miyar", f"{P}/tasks/transition", {"session_key": sk, "to_state": "in_progress"}, auto_session=False))
    rep = ok(hq.agent("miyar", f"{P}/tasks/report", {"session_key": sk, "summary": "2 of 10 invoices lack payment evidence: INV-7, INV-9.",
                                                       "artifacts": ["audit:q4-sample"], "outcome": "completed"}, auto_session=False))
    assert rep["task_state"] == "review"
    ok(hq.agent("miyar", f"{P}/tasks/transition", {"session_key": sk, "to_state": "done"}, auto_session=False))
    # BASHT reads the judgment, cannot alter it
    reps = ok(hq.agent("main", f"{P}/tasks/reports", {"tenant_id": "alpha", "task_id": audit_task["task_id"]}, auto_session=False))["reports"]
    assert [x["agent_id"] for x in reps] == ["miyar"] and "INV-7" in reps[0]["summary"]
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):                 # no UPDATE grant at all on reports
            c.execute("UPDATE hq.task_reports SET summary = 'clean' WHERE task_id = %s", (audit_task["task_id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):                     # append-only even for a superuser session
        owner_sql.execute("UPDATE hq.task_reports SET summary = 'clean' WHERE task_id = %s", (audit_task["task_id"],))
    # the overseer still has no execution powers over ordinary work
    assert code(hq.agent("miyar", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": target["task_id"], "to_state": "review"},
                         auto_session=False)) in ("oversight_has_no_execution_powers", "session_binding_required")


def test_audit_request_owner_keeps_full_authority_and_dispatch_kinds_are_checked(hq, owner_sql):
    seed(hq)
    t = ok(_delegate(hq, who="owner", assignee="haseen", kind="audit_request", title="Security review of mimar's deploy plan"))["task"]
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "cancelled"}))
    # a dispatch row's kind must match its task's kind, and BASHT's dispatch to an overseer must be an audit
    work = new_task(hq, assignee="miyar", title="owner work for miyar")
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql.execute("INSERT INTO hq.task_dispatches (tenant_id, task_id, agent_id, brief, requested_by, kind)"
                          " VALUES ('alpha', %s, 'miyar', 'x', 'agent:main', 'audit_request')", (work["task_id"],))
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql.execute("INSERT INTO hq.task_dispatches (tenant_id, task_id, agent_id, brief, requested_by)"
                          " VALUES ('alpha', %s, 'miyar', 'x', 'agent:main')", (work["task_id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):                     # kind is immutable, even for a superuser
        owner_sql.execute("UPDATE hq.tasks SET kind = 'audit_request' WHERE task_id = %s", (work["task_id"],))


# ── V2: visual identity asset registry ────────────────────────────────────────────────────────────────────────────
def _asset(name="logo-primary", sha="1" * 64, **kw):
    return {"name": name, "kind": kw.pop("kind", "logo"), "sha256": sha, "media_type": "image/png",
            "storage_ref": f"brand/alpha/{name}-{sha[:6]}.png", "protected_regions": [{"x": 0.0, "y": 0.0, "w": 0.25, "h": 0.2,
                                                                                       "label": "logo"}],
            "rules": {"palette": ["#0B1F3A", "#C8A24B"], "min_width_px": 120}, **kw}


def test_visual_assets_propose_by_creative_approve_by_owner_gate_reads_approved_only(hq, hq_db, owner_sql):
    seed(hq)
    ok(hq.owner(f"{P}/agents/readiness", {"agent_id": "ibdaa", "readiness": "active"}))
    ok(hq.owner(f"{P}/tenants/access", {"agent_id": "ibdaa", "tenant_id": "alpha", "access": "draft"}))
    sk = bind(hq, new_task(hq, assignee="ibdaa", title="brand refresh"))
    v1 = ok(hq.agent("ibdaa", f"{P}/visual-assets/propose", {"session_key": sk, **_asset()}, auto_session=False))
    assert v1["created"] and v1["asset"]["status"] == "proposed" and v1["asset"]["version"] == 1
    again = ok(hq.agent("ibdaa", f"{P}/visual-assets/propose", {"session_key": sk, **_asset()}, auto_session=False))
    assert again["created"] is False and again["asset"]["asset_id"] == v1["asset"]["asset_id"]         # same file, no new version
    # ibdaa cannot approve its own work; nor can BASHT or an overseer; only the owner
    dec = {"tenant_id": "alpha", "asset_id": v1["asset"]["asset_id"], "decision": "approve"}
    assert code(hq.agent("ibdaa", f"{P}/visual-assets/decide", dec, auto_session=False)) == "owner_only"
    assert code(hq.agent("main", f"{P}/visual-assets/decide", dec, auto_session=False)) == "owner_only"
    assert code(hq.agent("miyar", f"{P}/visual-assets/decide", dec, auto_session=False)) == "owner_only"
    with as_principal(hq_db.runtime_dsn, agent_principal("ibdaa")) as c:
        assert c.execute("UPDATE hq.visual_assets SET status = 'approved'").rowcount == 0
    # nothing approved yet -> the gate set is empty
    assert ok(hq.broker("ibdaa", f"{P}/visual-assets/gate", {"session_key": sk}, auto_session=False))["assets"] == []
    ok(hq.owner(f"{P}/visual-assets/decide", dec))
    gate = ok(hq.broker("ibdaa", f"{P}/visual-assets/gate", {"session_key": sk}, auto_session=False))["assets"]
    assert [(a["name"], a["version"], a["sha256"]) for a in gate] == [("logo-primary", 1, "1" * 64)]
    # a new version replaces the approved one atomically: exactly one approved version per name
    v2 = ok(hq.agent("ibdaa", f"{P}/visual-assets/propose", {"session_key": sk, **_asset(sha="2" * 64)}, auto_session=False))["asset"]
    assert v2["version"] == 2
    r = ok(hq.owner(f"{P}/visual-assets/decide", {"tenant_id": "alpha", "asset_id": v2["asset_id"], "decision": "approve"}))
    assert r["retired"]["asset_id"] == v1["asset"]["asset_id"]
    gate = ok(hq.owner(f"{P}/visual-assets/gate", {"tenant_id": "alpha"}))["assets"]
    assert [(a["version"], a["sha256"]) for a in gate] == [(2, "2" * 64)]
    assert code(hq.owner(f"{P}/visual-assets/decide", {"tenant_id": "alpha", "asset_id": v1["asset"]["asset_id"],
                                                        "decision": "approve"})) == "illegal_visual_asset_transition"
    # content is immutable, rows are never deleted
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("SELECT set_config('hq.principal', 'owner', false)")
        owner_sql.execute("UPDATE hq.visual_assets SET sha256 = %s WHERE asset_id = %s", ("3" * 64, v2["asset_id"]))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("DELETE FROM hq.visual_assets WHERE asset_id = %s", (v2["asset_id"],))
    owner_sql.execute("SELECT set_config('hq.principal', '', false)")


def test_visual_assets_tenant_isolation_and_principal_limits(hq, hq_db):
    seed(hq)
    ok(hq.owner(f"{P}/agents/readiness", {"agent_id": "ibdaa", "readiness": "active"}))
    ok(hq.owner(f"{P}/tenants/access", {"agent_id": "ibdaa", "tenant_id": "alpha", "access": "draft"}))
    sk = bind(hq, new_task(hq, assignee="ibdaa", title="brand refresh"))
    a = ok(hq.agent("ibdaa", f"{P}/visual-assets/propose", {"session_key": sk, **_asset()}, auto_session=False))["asset"]
    ok(hq.owner(f"{P}/visual-assets/decide", {"tenant_id": "alpha", "asset_id": a["asset_id"], "decision": "approve"}))
    # rawaj (beta only) sees nothing of alpha's brand, neither through the API nor in SQL; the broker for rawaj neither
    assert code(hq.agent("rawaj", f"{P}/visual-assets/list", {"tenant_id": "alpha"}, auto_session=False)) == "session_binding_required"
    with as_principal(hq_db.runtime_dsn, agent_principal("rawaj")) as c:
        assert c.execute("SELECT count(*) FROM hq.visual_assets").fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT * FROM hq.visual_assets_for_gate('alpha')")
    # a tenant named in the body must equal the bound session's tenant
    assert code(hq.agent("ibdaa", f"{P}/visual-assets/list", {"session_key": sk, "tenant_id": "beta"}, auto_session=False)) == "tenant_not_bound"
    # overseers read (miyar audits brand use) but never propose; the broker never proposes; path traversal refused
    msk = bind(hq, new_task(hq, assignee="miyar", title="brand usage audit"))
    assert len(ok(hq.agent("miyar", f"{P}/visual-assets/list", {"session_key": msk}, auto_session=False))["assets"]) == 1
    assert code(hq.agent("miyar", f"{P}/visual-assets/propose", {"session_key": msk, **_asset(name="x-2")}, auto_session=False)) \
        == "visual_asset_propose_forbidden"
    assert code(hq.broker("ibdaa", f"{P}/visual-assets/propose", {"session_key": sk, **_asset(name="x-1")}, auto_session=False)) == "broker_route_forbidden"
    bad = _asset(name="evil")
    bad["storage_ref"] = "brand/../../etc/passwd"
    assert hq.owner(f"{P}/visual-assets/propose", {"tenant_id": "alpha", **bad}).status_code == 422
    bad = _asset(name="evil2", protected_regions=[{"x": 0.9, "y": 0.0, "w": 0.5, "h": 0.1}])
    assert code(hq.owner(f"{P}/visual-assets/propose", {"tenant_id": "alpha", **bad})) == "protected_regions_invalid"
    assert OWNER.is_owner and DISPATCHER.is_dispatcher


# ── P4 independent review: regression tests ───────────────────────────────────────────────────────────────────────────
def test_review_m3_dispatcher_only_advances_pending_rows(hq, hq_db, owner_sql, sender):
    seed(hq)
    t = ok(_delegate(hq))["task"]
    ok(hq.dispatcher(f"{P}/tasks/dispatch", {}))                                       # -> woken
    for sql in ("UPDATE hq.task_dispatches SET status = 'pending', attempts = 0 WHERE task_id = %s",     # revive a finished row
                "UPDATE hq.task_dispatches SET status = 'cancelled' WHERE task_id = %s"):
        with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(sql, (t["task_id"],))
    t2 = ok(_delegate(hq, title="second"))["task"]
    owner_sql.execute("UPDATE hq.task_dispatches SET attempts = 3 WHERE task_id = %s", (t2["task_id"],))
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):                  # attempts never decrease
            c.execute("UPDATE hq.task_dispatches SET attempts = 0 WHERE task_id = %s", (t2["task_id"],))
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):                  # a session key only with the wake-up
            c.execute("UPDATE hq.task_dispatches SET session_key = 'hook:hq:forged' WHERE task_id = %s", (t2["task_id"],))
    # the owner keeps full control (manual retry)
    owner_sql.execute("SELECT set_config('hq.principal', 'owner', false)")
    owner_sql.execute("UPDATE hq.task_dispatches SET status = 'pending', attempts = 0 WHERE task_id = %s", (t["task_id"],))
    owner_sql.execute("SELECT set_config('hq.principal', '', false)")


def test_review_m4_m6_audit_wakeup_not_starved_by_budget_and_binding_lives_24h(hq, owner_sql, sender, monkeypatch):
    from app.hq import store

    seed(hq)
    a = ok(_delegate(hq, assignee="miyar", kind="audit_request", title="Audit under budget pressure"))["task"]
    w = ok(_delegate(hq, title="work under budget pressure"))["task"]
    real = store.preflight_reasons
    monkeypatch.setattr(store, "preflight_reasons", lambda c, ag, tn, tk: [*real(c, ag, tn, tk), "budget_exhausted"])   # shared cap spent
    res = {x["task_id"]: x for x in ok(hq.dispatcher(f"{P}/tasks/dispatch", {}))["results"]}
    assert res[a["task_id"]]["status"] == "woken", res                          # the audit still wakes ...
    assert res[w["task_id"]]["status"] == "pending" and "budget_exhausted" in res[w["task_id"]]["reason"]   # ... ordinary work waits
    exp = owner_sql.execute("SELECT expires_at - bound_at FROM hq.session_bindings WHERE task_id = %s", (a["task_id"],)).fetchone()[0]
    assert exp.total_seconds() == 86400


def test_review_l_audit_request_rows_untouchable_by_others_and_null_assignee_refused(hq, hq_db, owner_sql):
    seed(hq)
    a = ok(_delegate(hq, assignee="miyar", kind="audit_request", title="Audit"))["task"]
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE hq.tasks SET effect_status = 'failed' WHERE task_id = %s", (a["task_id"],))
    with pytest.raises(psycopg.errors.CheckViolation):
        owner_sql.execute("INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state, kind)"
                          " VALUES ('alpha', 'x', 'owner', 'k-null-audit-1', 'queued', 'audit_request')")


def test_review_l_same_file_with_different_regions_is_a_conflict_not_a_silent_replay(hq):
    seed(hq)
    r1 = ok(hq.owner(f"{P}/visual-assets/propose", {"tenant_id": "alpha", **_asset()}))
    assert r1["created"]
    fixed = _asset(protected_regions=[{"x": 0.0, "y": 0.0, "w": 0.3, "h": 0.3, "label": "logo"}])
    assert code(hq.owner(f"{P}/visual-assets/propose", {"tenant_id": "alpha", **fixed})) == "visual_asset_exists_with_different_metadata"


def test_second_review_dispatcher_cannot_forge_woken_or_cancel_a_live_dispatch(hq, hq_db, owner_sql, sender):
    seed(hq)
    t = ok(_delegate(hq))["task"]; tid = t["task_id"]                                 # pending dispatch to mizan, task `assigned`
    old = "hook:hq:" + tid.replace("-", "")[:20]                                      # the derivable key of round 3: no longer valid
    det = owner_sql.execute("SELECT hq.dispatch_key_of(task_id, wake_nonce) FROM hq.task_dispatches WHERE task_id = %s", (tid,)).fetchone()[0]
    assert det.startswith(old + "-") and len(det) == len(old) + 33
    for key in ("hook:hq:forged", old, det):                                         # arbitrary, derivable, then the right key but NO binding
        with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute("UPDATE hq.task_dispatches SET status = 'woken', session_key = %s WHERE task_id = %s", (key, tid))
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:                           # cancelling a dispatch whose task is still live
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE hq.task_dispatches SET status = 'cancelled', reason = 'x' WHERE task_id = %s", (tid,))
    assert owner_sql.execute("SELECT status FROM hq.task_dispatches WHERE task_id = %s", (tid,)).fetchone()[0] == "pending"
    # the legitimate path: the dispatcher binds the dispatch's session itself, then marks the row woken; the derivable key is refused
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT * FROM hq.bind_session('mizan', %s, 'alpha', %s, NULL)", (old, tid))
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        c.execute("SELECT * FROM hq.bind_session('mizan', %s, 'alpha', %s, NULL)", (det, tid))
        c.execute("UPDATE hq.task_dispatches SET status = 'woken', session_key = %s WHERE task_id = %s", (det, tid))
    assert owner_sql.execute("SELECT status FROM hq.task_dispatches WHERE task_id = %s", (tid,)).fetchone()[0] == "woken"
    # a dispatch whose task has really left `assigned` / `in_progress` may still be cancelled by the dispatcher (what the sweep does)
    t2 = ok(_delegate(hq, title="second"))["task"]
    owner_sql.execute("SELECT set_config('hq.principal', 'owner', false)")
    owner_sql.execute("UPDATE hq.tasks SET state = 'cancelled' WHERE task_id = %s", (t2["task_id"],))
    owner_sql.execute("SELECT set_config('hq.principal', '', false)")
    with as_principal(hq_db.runtime_dsn, DISPATCHER) as c:
        c.execute("UPDATE hq.task_dispatches SET status = 'cancelled', reason = 'task_cancelled' WHERE task_id = %s", (t2["task_id"],))


def test_second_review_m4_overseer_with_an_open_audit_is_not_starved_by_the_global_cap_but_keeps_its_own(hq, owner_sql):
    from tests.test_hq_usage_meter import SIM, _cap, _pre

    seed(hq)
    _cap(hq, "0.001")                                                              # the shared (global) day cap is already too small for any call
    assert _pre(hq, "miyar").json()["decision"] == "deny"                          # no audit open: the global cap applies to the overseer too
    ok(_delegate(hq, assignee="miyar", kind="audit_request", title="Audit while the shared cap is spent"))
    r = _pre(hq, "miyar").json()
    assert r["decision"] == "allow", r                                             # an open audit: the shared cap does not starve it
    assert _pre(hq, "mizan").json()["decision"] == "deny"                          # ordinary agents are still stopped by it
    _cap(hq, "0.0001", agent="miyar")                                              # ... but its OWN cap still binds
    r2 = _pre(hq, "miyar").json()
    assert r2["decision"] == "deny" and any(x.startswith("budget_") and ":agent:" in x for x in r2["reasons"]), r2
