"""HQ track 0018, round 5: two owner decisions (docs/hq/CP_TOOLS_DESIGN.md section 14).

(1) BASHT (`main`) MAY create top-level tasks (no parent) within its approved permissions, and the hourly counter is NOT the only brake:
    a main-rooted task (no parent, or under a main-rooted parent) needs WRITE access, no hold / kill switch, room under per-tenant caps on
    OPEN tasks and on tasks per hour (owner-set, 0 = revoked), passes the DLP scan, is flagged `origin` and audited with `notify_owner`.
    The database enforces the same in a trigger on hq.tasks (raw SQL, anchor tasks, replays).
(2) Notes / artifacts stay ISOLATED by default (task chain, trust domain). `share_task_id` (own task or an ancestor, same tenant and trust
    domain) shares a row with that task's whole subtree; anything else is the same 404 as a missing task; RLS enforces it too.
"""
import hashlib
import uuid

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, agent_principal, as_principal, bind, code, new_task, ok, seed, start


def dlg(hq, tenant, assignee="mizan", **kw):
    body = {"tenant_id": tenant, "title": "t-" + uuid.uuid4().hex[:6], "assignee": assignee, "brief": "do the work",
            "idempotency_key": "dlg-" + uuid.uuid4().hex[:12], **kw}
    return hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False)


def main_task(hq, tenant, **kw):
    body = {"tenant_id": tenant, "title": "plain " + uuid.uuid4().hex[:6], "idempotency_key": "mt-" + uuid.uuid4().hex[:12], **kw}
    return hq.agent("main", f"{P}/tasks", body, auto_session=False)


def caps(hq, scope, open_max, per_hour):
    return ok(hq.owner(f"{P}/tasks/top-level-caps", {"scope": scope, "open_max": open_max, "per_hour": per_hour}))


def rc(r):
    return r.status_code, code(r)


# ══════════════════════════════════ decision 1: main's top-level tasks ════════════════════════════════════════════════════════
def test_top_level_tasks_are_flagged_audited_and_capped_per_tenant(hq, owner_sql):
    seed(hq)
    made = [ok(dlg(hq, "beta", "rawaj"))["task"] for _ in range(5)]                    # default '*' caps: 10 open, 5 per hour
    assert {t["origin"] for t in made} == {"main_top_level"} and all(t["state"] == "assigned" for t in made)
    assert rc(dlg(hq, "beta", "rawaj")) == (429, "top_level_rate_limited")              # the per-tenant hourly cap ...
    assert rc(main_task(hq, "beta")) == (429, "top_level_rate_limited")                 # ... covers POST /tasks too
    assert ok(dlg(hq, "alpha", "mizan"))["task"]["origin"] == "main_top_level"         # another tenant has its own cap
    owner_body = {"tenant_id": "beta", "title": "owner", "assignee": "rawaj", "brief": "b", "idempotency_key": "own-" + uuid.uuid4().hex[:8]}
    assert ok(hq.owner(f"{P}/tasks/delegate", owner_body))["task"]["origin"] is None     # the owner is neither capped nor flagged
    ev = owner_sql.execute("SELECT tenant_id, outcome, detail FROM hq.audit_events WHERE action = 'task.main_top_level' ORDER BY seq").fetchall()
    assert [e[0] for e in ev] == ["beta"] * 5 + ["alpha"]
    assert all(e[1] == "created" and e[2]["notify_owner"] is True and e[2]["origin"] == "main_top_level" and e[2]["via"] == "delegate" for e in ev)
    assert [e[2]["last_hour"] for e in ev[:5]] == [1, 2, 3, 4, 5] and ev[4][2]["per_hour"] == 5 and ev[4][2]["open_max"] == 10
    refusals = owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE outcome = 'refused:top_level_rate_limited'").fetchone()[0]
    assert refusals == 2
    digest = ok(hq.owner(f"{P}/tasks/top-level-caps/list", {}))
    assert digest["caps"][0]["scope"] == "*" and {u["tenant_id"]: (u["open"], u["last_hour"]) for u in digest["usage"]} == {"alpha": (1, 1), "beta": (5, 5)}


def test_the_open_cap_counts_open_tasks_and_frees_when_one_finishes(hq, owner_sql):
    seed(hq)
    caps(hq, "beta", 2, 100)
    a = ok(dlg(hq, "beta", "rawaj"))["task"]
    ok(main_task(hq, "beta"))
    assert rc(dlg(hq, "beta", "rawaj")) == (409, "open_top_level_cap")
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": a["task_id"], "to_state": "cancelled"}))
    ok(dlg(hq, "beta", "rawaj"))                                                         # a terminal task no longer counts
    assert rc(dlg(hq, "beta", "rawaj")) == (409, "open_top_level_cap")


def test_an_anchor_task_and_everything_under_it_count(hq, owner_sql):
    """The round-4 anchor probe, again: main creates a parentless anchor with POST /tasks and delegates under it as a same-tenant parent.
    The anchor is flagged `main_top_level`, every child inherits `main_top_level_tree`, and all of them count against the tenant's caps
    (the global counter alone would allow 20 per hour)."""
    seed(hq)
    caps(hq, "beta", 10, 3)
    anchor = ok(main_task(hq, "beta", assignee="rawaj"))["task"]
    assert anchor["origin"] == "main_top_level"
    kids = [ok(dlg(hq, "beta", "rawaj", parent_task_id=anchor["task_id"]))["task"] for _ in range(2)]
    assert {k["origin"] for k in kids} == {"main_top_level_tree"}
    assert rc(dlg(hq, "beta", "rawaj", parent_task_id=anchor["task_id"])) == (429, "top_level_rate_limited")
    # work under a context the OWNER created is not main-rooted: only the global counter applies
    owner_parent = new_task(hq, tenant="beta", assignee="rawaj", title="owner context")
    child = ok(dlg(hq, "beta", "rawaj", parent_task_id=owner_parent["task_id"]))["task"]
    assert child["origin"] is None
    # a cross-tenant delegation is an owner-gated proposal, not a top-level task
    gated = ok(dlg(hq, "beta", "rawaj", parent_task_id=new_task(hq, tenant="alpha", assignee="mimar")["task_id"]))["task"]
    assert gated["owner_gate"] == "cross_tenant" and gated["origin"] is None


def test_an_exact_replay_at_the_cap_returns_the_existing_task(hq, owner_sql, hq_db):
    seed(hq)
    caps(hq, "alpha", 1, 1)
    body = {"tenant_id": "alpha", "title": "once", "assignee": "mizan", "brief": "b", "idempotency_key": "dlg-r5-replay-01"}
    a = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    b = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    assert b["created"] is False and b["task"]["task_id"] == a["task"]["task_id"]
    assert rc(hq.agent("main", f"{P}/tasks/delegate", {**body, "title": "other"}, auto_session=False)) == (409, "idempotency_key_reused_with_different_request")
    assert rc(dlg(hq, "alpha")) == (409, "open_top_level_cap")
    # the database copy: the same key through raw SQL at the cap is answered by ON CONFLICT, never refused by the trigger
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        assert c.execute("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state) VALUES"
                         " ('alpha', 'once', 'mizan', 'agent:main', 'dlg-r5-replay-01', 'assigned') ON CONFLICT (tenant_id, idempotency_key)"
                         " DO NOTHING RETURNING task_id").fetchone() is None
    assert owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE action = 'task.main_top_level'").fetchone()[0] == 1


def test_caps_of_zero_revoke_and_only_the_owner_sets_caps(hq, owner_sql, hq_db):
    seed(hq)
    caps(hq, "beta", 0, 5)
    assert rc(dlg(hq, "beta", "rawaj")) == (409, "open_top_level_cap")
    caps(hq, "beta", 5, 0)
    assert rc(main_task(hq, "beta")) == (429, "top_level_rate_limited")
    ok(dlg(hq, "alpha"))                                                                 # the '*' row still applies to alpha
    caps(hq, "*", 0, 0)                                                                  # revoked everywhere without an own row
    assert rc(dlg(hq, "alpha")) == (409, "open_top_level_cap")
    ev = owner_sql.execute("SELECT detail FROM hq.audit_events WHERE action = 'task.top_level_caps' ORDER BY seq").fetchall()
    assert [e[0]["revoked"] for e in ev] == [True, True, True]
    assert rc(hq.agent("main", f"{P}/tasks/top-level-caps", {"scope": "beta", "open_max": 99, "per_hour": 99}, auto_session=False)) == (403, "owner_only")
    assert rc(hq.agent("main", f"{P}/tasks/top-level-caps/list", {}, auto_session=False)) == (403, "owner_only")
    assert hq.owner(f"{P}/tasks/top-level-caps", {"scope": "be*", "open_max": 1, "per_hour": 1}).status_code == 422
    assert hq.owner(f"{P}/tasks/top-level-caps", {"scope": "beta", "open_max": -1, "per_hour": 1}).status_code == 422
    for sql in ("UPDATE hq.top_level_caps SET open_max = 99", "INSERT INTO hq.top_level_caps (scope, open_max, per_hour) VALUES ('alpha', 9, 9)",
                "DELETE FROM hq.top_level_caps", "SELECT hq.set_top_level_caps('alpha', 99, 99)"):
        with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(sql)
    # no row at all applies: fail closed
    owner_sql.execute("DELETE FROM hq.top_level_caps")
    owner_sql.execute("UPDATE hq.limits SET value = 1000 WHERE name = 'main_task_creations_per_hour'")
    assert rc(dlg(hq, "alpha")) == (409, "open_top_level_cap")


def test_a_top_level_task_needs_write_access(hq, owner_sql, hq_db):
    seed(hq)
    ok(hq.owner(f"{P}/tenants/access", {"agent_id": "main", "tenant_id": "beta", "access": "draft"}))
    assert rc(dlg(hq, "beta", "rawaj")) == (403, "top_level_needs_write_access")
    assert rc(main_task(hq, "beta")) == (403, "top_level_needs_write_access")
    parent = new_task(hq, tenant="beta", assignee="rawaj", title="owner context")
    ok(dlg(hq, "beta", "rawaj", parent_task_id=parent["task_id"]))                       # under the owner's context draft still suffices
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state) VALUES"
                  " ('beta', 'raw', 'rawaj', 'agent:main', 'raw-draft-0001', 'assigned')")
    assert owner_sql.execute("SELECT count(*) FROM hq.tasks WHERE origin IS NOT NULL").fetchone()[0] == 0


def test_holds_and_kill_switches_stop_top_level_creation(hq, owner_sql, hq_db):
    seed(hq)
    ok(hq.owner(f"{P}/kill-switch", {"scope": "tenant:beta", "active": True, "reason": "test"}))
    r = dlg(hq, "beta", "rawaj")
    assert rc(r) == (423, "held") and r.json()["detail"]["reasons"] == ["kill_switch_tenant"]
    ok(dlg(hq, "alpha"))                                                                 # another tenant: unaffected
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        c.execute("SAVEPOINT s")
        with pytest.raises(psycopg.Error, match="creation by main held"):
            c.execute("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state) VALUES"
                      " ('beta', 'raw', 'rawaj', 'agent:main', 'raw-held-0001', 'assigned')")
        c.execute("ROLLBACK TO s")
    ok(hq.owner(f"{P}/kill-switch", {"scope": "tenant:beta", "active": False}))
    ok(hq.agent("haseen", f"{P}/oversight/holds", {"scope_kind": "agent", "agent_id": "main", "reason": "check", "evidence_refs": ["e"]},
                auto_session=False))
    assert rc(dlg(hq, "beta", "rawaj")) == (423, "held")
    assert rc(main_task(hq, "alpha")) == (423, "held")


def test_the_free_text_of_a_top_level_task_is_scanned(hq, owner_sql):
    seed(hq)
    before = owner_sql.execute("SELECT count(*) FROM hq.tasks").fetchone()[0]
    assert rc(dlg(hq, "beta", "rawaj", brief="use key AKIAABCDEFGHIJKLMNOP for it")) == (422, "content_refused")
    assert rc(dlg(hq, "beta", "rawaj", brief="copy the Alpha ledger here")) == (422, "content_refused")      # another tenant's name
    assert rc(main_task(hq, "beta", title="tidy​up")) == (422, "hidden_characters_refused")
    assert owner_sql.execute("SELECT count(*) FROM hq.tasks").fetchone()[0] == before
    kinds = [r[0] for r in owner_sql.execute("SELECT kind FROM hq.dlp_refusals WHERE agent_id = 'main' AND route = 'task_top_level' ORDER BY refusal_id")]
    assert kinds == ["secret", "leak", "hidden"]
    ok(dlg(hq, "alpha", brief="copy the Alpha ledger here"))                                 # its own tenant's name is fine


def test_the_database_enforces_the_caps_and_the_origin(hq, owner_sql, hq_db):
    """No API: main's raw INSERTs pass the same trigger (caps, global counter), `origin` is computed and immutable for every role."""
    seed(hq)
    caps(hq, "beta", 10, 2)
    ins = ("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state, origin, parent_task_id) VALUES"
           " ('beta', 'raw', 'rawaj', 'agent:main', %s, 'assigned', %s, %s) RETURNING task_id, origin")
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        a = c.execute(ins, ("raw-cap-0001", None, None)).fetchone()
        assert a[1] == "main_top_level"                                                   # computed, the NULL from the caller is ignored
        b = c.execute(ins, ("raw-cap-0002", "main_top_level", a[0])).fetchone()
        assert b[1] == "main_top_level_tree"                                              # inherited, the forged value is ignored
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c, pytest.raises(psycopg.Error, match="top-level rate limit"):
        c.execute(ins, ("raw-cap-0003", None, None))                                      # the per-tenant hourly cap (2) in SQL
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("UPDATE hq.tasks SET state = 'assigned', origin = NULL WHERE task_id = %s", (a[0],))
    assert owner_sql.execute("SELECT count(*) FROM hq.tasks WHERE origin IS NOT NULL").fetchone()[0] == 2
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("UPDATE hq.tasks SET origin = NULL WHERE origin IS NOT NULL")      # the table owner too (trigger)
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'main_task_creations_per_hour'")
    owner_parent = new_task(hq, tenant="beta", assignee="rawaj")
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c, pytest.raises(psycopg.Error, match="rate limit"):
        c.execute(ins, ("raw-cap-0004", None, owner_parent["task_id"]))                  # the global counter, in SQL too
    # the API maps the database's refusal when the Python checks are raced or skipped
    assert rc(dlg(hq, "beta", "rawaj", parent_task_id=owner_parent["task_id"])) == (429, "delegation_rate_limited")
    # a forged origin by the OWNER (or anyone) on insert is overwritten too
    t = new_task(hq, tenant="alpha", assignee="mizan")
    assert t["origin"] is None


# ══════════════════════ decision 1: regressions of the independent review of round 5 ══════════════════════════════════════════
RAW_MAIN = ("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state, parent_task_id) VALUES"
            " (%s, 'raw', %s, %s, %s, 'assigned', %s) RETURNING task_id, origin, created_by, created_at")


def raw_as(hq_db, agent, tenant, key, *, created_by=None, parent=None, assignee="rawaj"):
    with as_principal(hq_db.runtime_dsn, agent_principal(agent)) as c:
        return c.execute(RAW_MAIN, (tenant, assignee, created_by or f"agent:{agent}", key, parent)).fetchone()


def test_a_child_of_an_unaccepted_proposal_is_refused_everywhere(hq, owner_sql, hq_db, monkeypatch):
    """Review H1: a cross-tenant proposal P (owner_gate, not main-rooted) was a same-tenant parent with origin NULL: a child of P skipped
    write access, holds, caps, DLP and the digest, and the dispatcher woke it while P was still proposed."""
    seed(hq)
    caps(hq, "beta", 0, 0)
    p = ok(dlg(hq, "beta", "rawaj", parent_task_id=new_task(hq, tenant="alpha", assignee="mimar")["task_id"]))["task"]
    assert p["state"] == "proposed" and p["owner_gate"] == "cross_tenant"
    r = dlg(hq, "beta", "rawaj", parent_task_id=p["task_id"], brief="use key AKIAABCDEFGHIJKLMNOP for it")
    assert rc(r) == (409, "parent_not_live")
    assert rc(main_task(hq, "beta", parent_task_id=p["task_id"])) == (409, "parent_not_live")
    assert rc(hq.owner(f"{P}/tasks", {"tenant_id": "beta", "title": "x", "idempotency_key": "own-under-prop-1", "parent_task_id": p["task_id"]})) == \
        (409, "parent_not_live")                                                         # no principal anchors work on a proposal
    with pytest.raises(psycopg.Error, match="parent task not live"):
        raw_as(hq_db, "main", "beta", "raw-under-prop-1", parent=p["task_id"])
    assert owner_sql.execute("SELECT count(*) FROM hq.tasks WHERE parent_task_id = %s", (p["task_id"],)).fetchone()[0] == 0
    # once the OWNER accepts P, work under it is main-rooted (P was created by main): the caps apply (0 / 0 here) and so does DLP
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": p["task_id"], "to_state": "assigned"}))
    assert rc(dlg(hq, "beta", "rawaj", parent_task_id=p["task_id"])) == (409, "open_top_level_cap")
    caps(hq, "beta", 5, 5)
    assert rc(dlg(hq, "beta", "rawaj", parent_task_id=p["task_id"], brief="use key AKIAABCDEFGHIJKLMNOP for it")) == (422, "content_refused")
    kid = ok(dlg(hq, "beta", "rawaj", parent_task_id=p["task_id"]))["task"]
    assert kid["origin"] == "main_top_level_tree"
    assert owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE action = 'task.main_top_level' AND task_id = %s",
                             (kid["task_id"],)).fetchone()[0] == 1


def test_the_dispatcher_never_wakes_a_task_under_a_proposed_parent(hq, owner_sql, hq_db, monkeypatch):
    """Belt and braces for H1: a child that exists under a proposed parent (planted with the triggers off) is not woken."""
    from app.hq import dispatch
    seed(hq)
    sent = []
    monkeypatch.setattr(dispatch, "SENDER", lambda url, token, body: (sent.append(body) or (200, "")))
    monkeypatch.setenv("HQ_HOOKS_URL_TDA", "http://127.0.0.1:9/hooks/agent")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDA", "lab-hooks-token-0123456789abcdef")
    p = ok(dlg(hq, "beta", "rawaj", parent_task_id=new_task(hq, tenant="alpha", assignee="mimar")["task_id"]))["task"]
    owner_sql.execute("SET session_replication_role = replica")                        # plant the pre-fix state
    kid = owner_sql.execute("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state, parent_task_id, delegation_depth)"
                            " VALUES ('beta', 'planted', 'rawaj', 'agent:main', 'planted-kid-01', 'assigned', %s, 2) RETURNING task_id",
                            (p["task_id"],)).fetchone()[0]
    owner_sql.execute("INSERT INTO hq.task_dispatches (tenant_id, task_id, agent_id, brief, requested_by, kind) VALUES"
                      " ('beta', %s, 'rawaj', 'b', 'agent:main', 'work')", (kid,))
    owner_sql.execute("SET session_replication_role = origin")
    res = ok(hq.dispatcher(f"{P}/tasks/dispatch", {"limit": 20}))
    assert res["processed"] == 0 and sent == []
    assert owner_sql.execute("SELECT status FROM hq.task_dispatches WHERE task_id = %s", (kid,)).fetchone()[0] == "pending"
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:                 # answers the owner / dispatcher only
        assert c.execute("SELECT hq.task_chain_blocker('beta', %s)", (kid,)).fetchone()[0] is None


def test_created_by_must_be_the_inserting_principal(hq, owner_sql, hq_db):
    """Review H2: raw SQL as main with created_by = 'agent:rawaj' / 'owner' / 'agent:mizan' escaped every counter (they count
    created_by = 'agent:main') and wrote no digest event."""
    seed(hq)
    caps(hq, "beta", 1, 1)
    for i, forged in enumerate(["agent:rawaj", "owner", "agent:mizan"]):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="created_by must be the inserting principal"):
            raw_as(hq_db, "main", "beta", f"raw-forge-{i:04d}", created_by=forged)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="created_by"):         # and nobody creates in main's name
        raw_as(hq_db, "rawaj", "beta", "raw-forge-rawaj-1", created_by="agent:main")
    assert raw_as(hq_db, "main", "beta", "raw-forge-ok-01")[1] == "main_top_level"
    with pytest.raises(psycopg.Error, match="open top-level cap"):
        raw_as(hq_db, "main", "beta", "raw-forge-ok-02")
    assert owner_sql.execute("SELECT created_by, count(*) FROM hq.tasks WHERE tenant_id = 'beta' GROUP BY 1").fetchall() == [("agent:main", 1)]
    assert ok(main_task(hq, "alpha"))["task"]["created_by"] == "agent:main"              # the API's own inserts are unaffected
    assert new_task(hq, tenant="alpha")["created_by"] == "owner"


def test_created_at_is_the_database_clock(hq, owner_sql, hq_db):
    """Review H3: a backdated created_at (now() - 2 h) escaped the hourly counters."""
    seed(hq)
    caps(hq, "beta", 100, 1)
    ins = ("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state, created_at, updated_at) VALUES"
           " ('beta', 'raw', 'rawaj', 'agent:main', %s, 'assigned', now() - interval '2 hours', now() - interval '2 hours')"
           " RETURNING created_at > now() - interval '1 minute', updated_at > now() - interval '1 minute'")
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        assert c.execute(ins, ("raw-back-0001",)).fetchone() == (True, True)
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c, pytest.raises(psycopg.Error, match="top-level rate limit"):
        c.execute(ins, ("raw-back-0002",))
    assert rc(dlg(hq, "beta", "rawaj")) == (429, "top_level_rate_limited")


def test_an_owner_parent_must_be_live_and_holds_and_dlp_bind_every_creation_by_main(hq, owner_sql, hq_db):
    """Review M4: an owner-created task (even cancelled) anchored main's work past the kill switch, write access and DLP."""
    seed(hq)
    ok(hq.owner(f"{P}/tenants/access", {"agent_id": "main", "tenant_id": "beta", "access": "draft"}))
    dead = new_task(hq, tenant="beta", assignee="rawaj", title="old owner task")
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": dead["task_id"], "to_state": "cancelled"}))
    live = new_task(hq, tenant="beta", assignee="rawaj", title="live owner task")
    assert rc(dlg(hq, "beta", "rawaj", parent_task_id=dead["task_id"])) == (409, "parent_not_live")
    with pytest.raises(psycopg.Error, match="parent task not live"):
        raw_as(hq_db, "main", "beta", "raw-dead-0001", parent=dead["task_id"])
    # under a LIVE owner parent draft access is enough, but DLP and holds apply
    r = dlg(hq, "beta", "rawaj", parent_task_id=live["task_id"], brief="use key AKIAABCDEFGHIJKLMNOP for it")
    assert rc(r) == (422, "content_refused")
    assert owner_sql.execute("SELECT route FROM hq.dlp_refusals WHERE agent_id = 'main'").fetchall() == [("task_main",)]
    ok(hq.owner(f"{P}/kill-switch", {"scope": "agent:main", "active": True, "reason": "test"}))
    r = dlg(hq, "beta", "rawaj", parent_task_id=live["task_id"])
    assert rc(r) == (423, "held") and r.json()["detail"]["reasons"] == ["kill_switch_agent"]
    with pytest.raises(psycopg.Error, match="creation by main held"):
        raw_as(hq_db, "main", "beta", "raw-held-0002", parent=live["task_id"])
    r = dlg(hq, "beta", "rawaj", parent_task_id=new_task(hq, tenant="alpha", assignee="mimar")["task_id"])
    assert rc(r) == (423, "held")                                                        # a cross-tenant proposal too
    ok(hq.owner(f"{P}/kill-switch", {"scope": "agent:main", "active": False}))
    # a hold on the PARENT task stops work under it (same scope in the API and in the database)
    ok(hq.agent("haseen", f"{P}/oversight/holds", {"scope_kind": "task", "tenant_id": "beta", "task_id": live["task_id"], "reason": "check",
                                                    "evidence_refs": ["e"]}, auto_session=False))
    r = dlg(hq, "beta", "rawaj", parent_task_id=live["task_id"])
    assert rc(r) == (423, "held") and r.json()["detail"]["reasons"] == ["oversight_hold"]
    with pytest.raises(psycopg.Error, match="creation by main held"):
        raw_as(hq_db, "main", "beta", "raw-held-0003", parent=live["task_id"])
    other = new_task(hq, tenant="beta", assignee="rawaj", title="other owner task")
    assert ok(dlg(hq, "beta", "rawaj", parent_task_id=other["task_id"]))["task"]["origin"] is None


def test_every_main_rooted_insert_writes_one_digest_event(hq, owner_sql, hq_db):
    """Review M5: raw-SQL creations passed the trigger but wrote no `task.main_top_level` event; the API path must not log twice."""
    seed(hq)
    caps(hq, "beta", 10, 10)
    a = raw_as(hq_db, "main", "beta", "raw-digest-01")
    b = raw_as(hq_db, "main", "beta", "raw-digest-02", parent=a[0])
    t = ok(dlg(hq, "beta", "rawaj"))["task"]
    m = ok(main_task(hq, "beta"))["task"]
    ev = owner_sql.execute("SELECT task_id::text, actor, gateway, outcome, detail FROM hq.audit_events WHERE action = 'task.main_top_level'"
                           " ORDER BY seq").fetchall()
    assert [e[0] for e in ev] == [str(a[0]), str(b[0]), t["task_id"], m["task_id"]]     # exactly one per task
    assert {(e[1], e[2], e[3]) for e in ev} == {("agent:main", "TD-A", "created")}
    assert [e[4]["via"] for e in ev] == ["sql", "sql", "delegate", "tasks"]
    assert [e[4]["origin"] for e in ev] == ["main_top_level", "main_top_level_tree", "main_top_level", "main_top_level"]
    assert [(e[4]["open"], e[4]["last_hour"], e[4]["open_max"], e[4]["per_hour"]) for e in ev] == [(i, i, 10, 10) for i in (1, 2, 3, 4)]
    assert all(e[4]["notify_owner"] is True for e in ev) and ev[1][4]["parent"] == str(a[0])
    # an owner-gated proposal and work under a live owner parent are not main-rooted: no digest event of this kind
    ok(dlg(hq, "beta", "rawaj", parent_task_id=new_task(hq, tenant="alpha", assignee="mimar")["task_id"]))
    ok(dlg(hq, "beta", "rawaj", parent_task_id=new_task(hq, tenant="beta", assignee="rawaj")["task_id"]))
    assert owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE action = 'task.main_top_level'").fetchone()[0] == 4
    other = owner_sql.execute("SELECT detail FROM hq.audit_events WHERE action = 'task.main_created' ORDER BY seq").fetchall()
    assert [(d[0]["rooted"], d[0]["owner_gate"], d[0]["notify_owner"]) for d in other] == [(False, "cross_tenant", True), (False, None, True)]


def test_cancelling_frees_the_open_cap_but_never_the_hourly_cap(hq, owner_sql):
    seed(hq)
    caps(hq, "beta", 1, 2)
    for _ in range(2):
        t = ok(dlg(hq, "beta", "rawaj"))["task"]
        ok(hq.agent("main", f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": t["task_id"], "to_state": "cancelled"}, auto_session=False))
    assert rc(dlg(hq, "beta", "rawaj")) == (429, "top_level_rate_limited")


def test_an_upgrade_backfills_origin_for_existing_tasks(tmp_path):
    """Codex (PR #78) new-8: 0018 on a database that already holds tasks must flag main's earlier parentless tasks and the work under them
    (otherwise they escape the caps and their children stay unflagged), before the immutable-origin guard exists."""
    import shutil

    from app.db.migrate import migrate
    from app.hq.migrate import HQ_MIGRATIONS_DIR, migrate_hq
    from tests import pg_support

    old = tmp_path / "upto_0017"
    old.mkdir()
    for f in HQ_MIGRATIONS_DIR.glob("*.sql"):
        if f.name[:4] <= "0017":
            shutil.copy(f, old / f.name)
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            migrate(c)
            assert migrate_hq(c, old)[-1] == "0017"
            c.execute("INSERT INTO hq.tenants (tenant_id, display_name) VALUES ('alpha', 'Alpha'), ('beta', 'Beta')")
            c.execute("INSERT INTO hq.agent_tenant_access (agent_id, tenant_id, access) VALUES ('main', 'beta', 'write'), ('main', 'alpha', 'write')")
            ids = {}

            def t(name, by, tenant="beta", parent=None, state="assigned", gate=None):
                ids[name] = c.execute(
                    "INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state, parent_task_id, owner_gate, origin_tenant_id,"
                    " origin_task_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING task_id",
                    (tenant, name, by, f"seed-{name}-0001", state, ids.get(parent), "cross_tenant" if gate else None,
                     "alpha" if gate else None, ids.get(gate))).fetchone()[0]

            t("a_alpha", "owner", tenant="alpha")
            t("main_top", "agent:main")                                  # -> main_top_level
            t("main_kid", "agent:main", parent="main_top")              # -> tree
            t("agent_kid", "agent:rawaj", parent="main_top")            # -> tree (inherited; not counted)
            t("owner_top", "owner")                                      # -> NULL
            t("main_under_owner", "agent:main", parent="owner_top")     # -> NULL
            t("proposal", "agent:main", state="proposed", gate="a_alpha")  # -> NULL (owner-gated)
            t("main_under_proposal", "agent:main", parent="proposal")   # the pre-fix hole -> tree
            t("main_done", "agent:main", state="done")                   # -> main_top_level (counts in the hour, not open)
            assert migrate_hq(c) == ["0018"]
            got = dict(c.execute("SELECT title, origin FROM hq.tasks").fetchall())
            assert got == {"a_alpha": None, "main_top": "main_top_level", "main_kid": "main_top_level_tree", "agent_kid": "main_top_level_tree",
                           "owner_top": None, "main_under_owner": None, "proposal": None, "main_under_proposal": "main_top_level_tree",
                           "main_done": "main_top_level"}
            c.execute("INSERT INTO hq.top_level_caps (scope, open_max, per_hour) VALUES ('beta', 4, 5)")
            ins = ("INSERT INTO hq.tasks (tenant_id, title, created_by, idempotency_key, state) VALUES"
                   " ('beta', 'new', 'agent:main', %s, 'assigned')")
            principal = ("SELECT set_config('hq.principal', 'agent', true), set_config('hq.agent_id', 'main', true),"
                         " set_config('hq.gateway', 'TD-A', true)")
            with c.transaction():                                         # open: main_top, main_kid, main_under_proposal = 3 of 4
                c.execute(principal)
                c.execute(ins, ("new-main-0001",))
            with pytest.raises(psycopg.Error, match="open top-level cap"), c.transaction():
                c.execute(principal)
                c.execute(ins, ("new-main-0002",))
            c.execute("UPDATE hq.top_level_caps SET open_max = 100 WHERE scope = 'beta'")
            with pytest.raises(psycopg.Error, match="top-level rate limit"), c.transaction():  # last hour: 4 backfilled + 1 = 5 of 5
                c.execute(principal)
                c.execute(ins, ("new-main-0003",))
    finally:
        next(gen, None)


# ── second review round (C1..C7) ──────────────────────────────────────────────────────────────────────────────────────────────
PRIN_SQL = ("SELECT set_config('hq.principal', 'agent', true), set_config('hq.agent_id', %s, true), set_config('hq.gateway', %s, true)")


def test_task_creation_refuses_repeatable_read(hq, hq_db, owner_sql):
    """C1: under REPEATABLE READ the guard read the snapshot taken before main's advisory lock (6 parallel inserts passed a cap of 2; a kill
    switch turned on after the snapshot was not seen). Every principal-bound insert now needs READ COMMITTED."""
    import threading

    seed(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'main_task_creations_per_hour'")
    anchor = new_task(hq, tenant="beta", assignee="rawaj", title="owner anchor")
    barrier, res = threading.Barrier(6), []

    def worker(i):
        with psycopg.connect(hq_db.runtime_dsn, autocommit=True) as c:
            try:
                c.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
                c.execute(PRIN_SQL, ("main", "TD-A"))
                c.execute("SELECT count(*) FROM hq.tasks").fetchone()
                barrier.wait()
                c.execute(RAW_MAIN, ("beta", "rawaj", "agent:main", f"rr-glob-{i:04d}", anchor["task_id"]))
                c.execute("COMMIT")
                res.append("ok")
            except psycopg.Error as e:
                res.append(e.sqlstate)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert res == ["25000"] * 6                                                           # invalid_transaction_state
    for agent, gw, by in (("main", "TD-A", "agent:main"), ("rawaj", "TD-A", "agent:rawaj")):
        with psycopg.connect(hq_db.runtime_dsn, autocommit=True) as c:
            c.execute("BEGIN ISOLATION LEVEL SERIALIZABLE")
            c.execute(PRIN_SQL, (agent, gw))
            with pytest.raises(psycopg.Error, match="task creation requires READ COMMITTED"):
                c.execute(RAW_MAIN, ("beta", "rawaj", by, f"rr-{agent}-0001", None))
    assert owner_sql.execute("SELECT count(*) FROM hq.tasks WHERE idempotency_key LIKE 'rr-%%'").fetchone()[0] == 0


def test_created_at_is_the_insert_time_not_the_transaction_start(hq, hq_db):
    """C2: now() is the transaction start; the stamp (and the windows) use clock_timestamp()."""
    import time

    seed(hq)
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        time.sleep(1.5)
        c.execute(RAW_MAIN, ("beta", "rawaj", "agent:main", "slow-tx-0001", None))
        lag = c.execute("SELECT extract(epoch FROM clock_timestamp() - created_at), extract(epoch FROM created_at - now())"
                        " FROM hq.tasks WHERE idempotency_key = 'slow-tx-0001'").fetchone()
    assert lag[0] < 1 and lag[1] > 1


def test_a_concurrent_cancel_of_the_parent_is_seen(hq, hq_db, owner_sql):
    """C3: the FK takes KEY SHARE only, which does not conflict with the owner's cancel; the guard locks the parent FOR SHARE, waits for the
    cancel and then sees it."""
    import threading

    seed(hq)
    anchor = new_task(hq, tenant="beta", assignee="rawaj", title="owner anchor")
    oc = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
    try:
        oc.execute("BEGIN")
        oc.execute("SELECT set_config('hq.principal', 'owner', true), set_config('hq.owner_ref', 'x', true)")
        oc.execute("UPDATE hq.tasks SET state = 'cancelled' WHERE tenant_id = 'beta' AND task_id = %s", (anchor["task_id"],))
        out = {}

        def child():
            try:
                raw_as(hq_db, "main", "beta", "race-kid-0001", parent=anchor["task_id"])
                out["r"] = "inserted"
            except psycopg.Error as e:
                out["r"] = str(e).splitlines()[0]

        t = threading.Thread(target=child)
        t.start()
        t.join(2)
        assert t.is_alive()                                                                # waits for the owner's transaction
        oc.execute("COMMIT")
        t.join(10)
    finally:
        oc.close()
    assert out["r"] == "parent task not live"


def test_finished_parents_block_only_mains_work(hq, owner_sql, hq_db):
    """C4: the live-parent rule blocked overseers' requests under a failed task and the owner's follow-ups under a done one. A `proposed`
    parent is refused for everyone; a finished one only for main's `work`."""
    seed(hq)
    failed = new_task(hq, tenant="alpha", assignee="mizan")
    for s in ("in_progress", "failed"):
        ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": failed["task_id"], "to_state": s}))
    for kind in ("remediation_request", "evidence_request"):
        r = hq.agent("miyar", f"{P}/tasks", {"tenant_id": "alpha", "title": "fix it", "idempotency_key": f"ov-{kind[:3]}-000001",
                                             "kind": kind, "parent_task_id": failed["task_id"]}, auto_session=False)
        assert ok(r)["task"]["state"] == "proposed"
    done = new_task(hq, tenant="alpha", assignee="mizan")
    for s in ("in_progress", "done"):
        ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": done["task_id"], "to_state": s}))
    fu = ok(hq.owner(f"{P}/tasks", {"tenant_id": "alpha", "title": "follow-up", "idempotency_key": "own-fu-00001", "parent_task_id": done["task_id"]}))
    assert fu["task"]["state"] == "queued"
    owner_dlg = {"tenant_id": "alpha", "title": "follow-up 2", "assignee": "mizan", "brief": "b", "idempotency_key": "own-fu-00002",
                 "parent_task_id": done["task_id"]}
    ok(hq.owner(f"{P}/tasks/delegate", owner_dlg))
    assert rc(dlg(hq, "alpha", parent_task_id=done["task_id"])) == (409, "parent_not_live")       # main's work: refused
    with pytest.raises(psycopg.Error, match="parent task not live"):
        raw_as(hq_db, "main", "alpha", "raw-done-0001", parent=done["task_id"], assignee="mizan")
    # main's AUDIT request under a finished owner task is allowed, but it is main-rooted (no live owner anchor): the caps apply
    caps(hq, "alpha", 0, 0)
    r = dlg(hq, "alpha", "miyar", kind="audit_request", parent_task_id=done["task_id"])
    assert rc(r) == (409, "open_top_level_cap")
    caps(hq, "alpha", 5, 5)
    assert ok(dlg(hq, "alpha", "miyar", kind="audit_request", parent_task_id=done["task_id"]))["task"]["origin"] == "main_top_level_tree"


def test_the_origin_task_of_a_proposal_is_no_oracle(hq, hq_db, owner_sql):
    """C5: a raw proposal whose origin task is in a tenant main cannot read answered differently for a dead, a live and a missing task."""
    seed(hq, access={("main", "beta"): "write", ("rawaj", "beta"): "write"})               # main: NO access to alpha
    dead = new_task(hq, tenant="alpha", assignee="mizan", title="secret alpha")
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": dead["task_id"], "to_state": "cancelled"}))
    live = new_task(hq, tenant="alpha", assignee="mizan", title="secret alpha 2")
    q = ("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state, owner_gate, origin_tenant_id, origin_task_id)"
         " VALUES ('beta', 'p', 'rawaj', 'agent:main', %s, 'proposed', 'cross_tenant', 'alpha', %s)")
    answers = set()
    for name, tid in [("dead", dead["task_id"]), ("live", live["task_id"]), ("random", uuid.uuid4())]:
        with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c, pytest.raises(psycopg.Error) as ei:
            c.execute(q, (f"orac-{name}-0001", tid))
        answers.add((ei.value.sqlstate, str(ei.value).splitlines()[0]))
    assert answers == {("HQ409", "parent task not live")}


def test_mains_work_under_an_owner_anchor_is_digested_and_dies_with_the_anchor(hq, owner_sql, monkeypatch):
    """C6: under a live owner task main's work needs draft only and has no per-tenant caps (by design: hold / kill switch, DLP, the global
    counter and the digest govern it); every such task writes `task.main_created`, and once the owner ends the anchor the dispatcher blocks
    the pending dispatches of main's children instead of waking them. The owner's own follow-up under a finished task is woken."""
    from app.hq import dispatch
    seed(hq)
    sent = []
    monkeypatch.setattr(dispatch, "SENDER", lambda url, token, body: (sent.append(body) or (200, "")))
    monkeypatch.setenv("HQ_HOOKS_URL_TDA", "http://127.0.0.1:9/hooks/agent")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDA", "lab-hooks-token-0123456789abcdef")
    ok(hq.owner(f"{P}/tenants/access", {"agent_id": "main", "tenant_id": "beta", "access": "draft"}))
    caps(hq, "beta", 0, 0)
    anchor = new_task(hq, tenant="beta", assignee="rawaj", title="owner anchor")
    kids = [ok(dlg(hq, "beta", "rawaj", parent_task_id=anchor["task_id"]))["task"] for _ in range(3)]
    assert {k["origin"] for k in kids} == {None}
    ev = owner_sql.execute("SELECT task_id::text, detail FROM hq.audit_events WHERE action = 'task.main_created' ORDER BY seq").fetchall()
    assert [e[0] for e in ev] == [k["task_id"] for k in kids]
    assert [(e[1]["rooted"], e[1]["main_per_hour"], e[1]["notify_owner"], "main_last_hour" in e[1]) for e in ev] == [(False, 20, True, False)] * 3
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "beta", "task_id": anchor["task_id"], "to_state": "cancelled"}))
    owner_kid = ok(hq.owner(f"{P}/tasks/delegate", {"tenant_id": "beta", "title": "owner follow-up", "assignee": "rawaj", "brief": "b",
                                                    "idempotency_key": "own-fu-anchor-1", "parent_task_id": anchor["task_id"]}))["task"]
    res = ok(hq.dispatcher(f"{P}/tasks/dispatch", {"limit": 20}))
    by_task = {r["task_id"]: (r["status"], r["reason"]) for r in res["results"]}
    assert {by_task[k["task_id"]] for k in kids} == {("blocked", "parent_not_live")}
    assert by_task[owner_kid["task_id"]] == ("woken", None) and len(sent) == 1
    assert owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE action = 'task.dispatch' AND outcome = 'blocked'").fetchone()[0] == 3


def _hooks(monkeypatch):
    from app.hq import dispatch
    sent = []
    monkeypatch.setattr(dispatch, "SENDER", lambda url, token, body: (sent.append(body) or (200, "")))
    monkeypatch.setenv("HQ_HOOKS_URL_TDA", "http://127.0.0.1:9/hooks/agent")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDA", "lab-hooks-token-0123456789abcdef")
    return sent


def _owner_child_under_cancelled_anchor(hq, key):
    a = new_task(hq, tenant="alpha", assignee="mizan", title="anchor")
    t = ok(hq.owner(f"{P}/tasks", {"tenant_id": "alpha", "title": "owner child", "assignee": "mizan", "idempotency_key": key,
                                   "parent_task_id": a["task_id"]}))["task"]
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": a["task_id"], "to_state": "cancelled"}))
    return a, t


def test_main_cannot_attach_a_wake_up_to_a_task_it_did_not_create(hq, owner_sql, hq_db, monkeypatch):
    """Third review: main inserted a dispatch (its own brief) for an OWNER-created task under a cancelled anchor, by raw SQL or by replaying
    the owner's idempotency key through /tasks/delegate, and the dispatcher woke it (it only blocked tasks main had created)."""
    sent = _hooks(monkeypatch)
    seed(hq)
    a, t = _owner_child_under_cancelled_anchor(hq, "own-ch-r3-0001")
    # (c) the insert policy: main requests a wake-up only for a task main created
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("INSERT INTO hq.task_dispatches (tenant_id, task_id, agent_id, brief, requested_by, kind) VALUES"
                  " ('alpha', %s, 'mizan', 'do X now', 'agent:main', 'work')", (t["task_id"],))
    # (b) a replay of someone else's key attaches nothing
    r = hq.agent("main", f"{P}/tasks/delegate", {"tenant_id": "alpha", "title": "owner child", "assignee": "mizan", "brief": "main's brief",
                                                 "idempotency_key": "own-ch-r3-0001", "parent_task_id": a["task_id"]}, auto_session=False)
    assert r.status_code == 409 and r.json() == {"detail": {"code": "idempotency_conflict"}}
    assert owner_sql.execute("SELECT count(*) FROM hq.task_dispatches WHERE task_id = %s", (t["task_id"],)).fetchone()[0] == 0
    # main's own delegation and its exact replay still work; the owner still dispatches its own tasks
    body = {"tenant_id": "alpha", "title": "mine", "assignee": "mizan", "brief": "b", "idempotency_key": "dlg-r3-own-0001"}
    first = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    assert ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))["task"]["task_id"] == first["task"]["task_id"]
    ok(hq.owner(f"{P}/tasks/delegate", {**body, "idempotency_key": "own-dlg-r3-0001"}))
    # (a) a dispatch main requested (planted as before the policy) under a finished anchor is blocked, even on the owner's task
    owner_sql.execute("INSERT INTO hq.task_dispatches (tenant_id, task_id, agent_id, brief, requested_by, kind) VALUES"
                      " ('alpha', %s, 'mizan', 'do X now', 'agent:main', 'work')", (t["task_id"],))
    res = ok(hq.dispatcher(f"{P}/tasks/dispatch", {"limit": 20}))
    by_task = {x["task_id"]: (x["status"], x["reason"]) for x in res["results"]}
    assert by_task[t["task_id"]] == ("blocked", "parent_not_live")
    assert all(b["sessionKey"] and t["task_id"].replace("-", "")[:20] not in b["sessionKey"] for b in sent)


def test_a_delegate_replay_that_attaches_a_new_brief_is_scanned(hq, owner_sql):
    """Codex (PR #78, fd1326b): main made a task with POST /tasks, then /tasks/delegate with the same key: the replay path skipped DLP, the
    dispatch row was attached with an unscanned brief and woken. A new brief is now scanned before the dispatch exists."""
    seed(hq)
    for key, brief, want in (("mt-dlg-scan-0001", "use key AKIAABCDEFGHIJKLMNOP for it", (422, "content_refused")),
                             ("mt-dlg-scan-0002", "tidy\u200bup the ledger", (422, "hidden_characters_refused"))):
        t = ok(hq.agent("main", f"{P}/tasks", {"tenant_id": "beta", "title": "same", "assignee": "rawaj", "idempotency_key": key},
                        auto_session=False))["task"]
        r = hq.agent("main", f"{P}/tasks/delegate", {"tenant_id": "beta", "title": "same", "assignee": "rawaj", "brief": brief,
                                                     "idempotency_key": key}, auto_session=False)
        assert rc(r) == want
        assert owner_sql.execute("SELECT count(*) FROM hq.task_dispatches WHERE task_id = %s", (t["task_id"],)).fetchone()[0] == 0
    assert [x[0] for x in owner_sql.execute("SELECT route FROM hq.dlp_refusals WHERE agent_id = 'main' ORDER BY refusal_id")] == \
        ["task_top_level", "task_top_level"]
    # the clean variant attaches the brief; repeating it is a genuine replay (nothing new, nothing scanned or counted)
    t = ok(hq.agent("main", f"{P}/tasks", {"tenant_id": "beta", "title": "same", "assignee": "rawaj", "idempotency_key": "mt-dlg-scan-0003"},
                    auto_session=False))["task"]
    body = {"tenant_id": "beta", "title": "same", "assignee": "rawaj", "brief": "do the work", "idempotency_key": "mt-dlg-scan-0003"}
    first = ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))
    assert first["created"] is False and first["task"]["task_id"] == t["task_id"] and first["dispatch"]["status"] == "pending"
    assert ok(hq.agent("main", f"{P}/tasks/delegate", body, auto_session=False))["dispatch"]["status"] == "pending"
    assert owner_sql.execute("SELECT count(*) FROM hq.task_dispatches WHERE task_id = %s", (t["task_id"],)).fetchone()[0] == 1


def test_mains_audit_request_under_a_finished_owner_task_is_woken(hq, owner_sql, monkeypatch):
    """Codex (PR #78, fd1326b): the dispatcher blocked every dispatch of main's under a finished ancestor, so the allowed audit request
    under a failed / cancelled task was created but never ran. Only `work` is blocked, mirroring the creation rule."""
    sent = _hooks(monkeypatch)
    monkeypatch.setenv("HQ_HOOKS_URL_TDB", "http://127.0.0.1:9/hooks/agent")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDB", "lab-hooks-token-tdb-0123456789abcdef")
    seed(hq)
    failed = new_task(hq, tenant="alpha", assignee="mizan")
    for s_ in ("in_progress", "failed"):
        ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": failed["task_id"], "to_state": s_}))
    audit_t = ok(dlg(hq, "alpha", "miyar", kind="audit_request", parent_task_id=failed["task_id"]))["task"]
    assert rc(dlg(hq, "alpha", "mizan", parent_task_id=failed["task_id"])) == (409, "parent_not_live")      # main's work: refused
    # a main work task under the same anchor that predates the rule (planted) is blocked, the audit request is woken
    owner_sql.execute("SET session_replication_role = replica")
    work = owner_sql.execute("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state, parent_task_id, delegation_depth)"
                             " VALUES ('alpha', 'old work', 'mizan', 'agent:main', 'planted-work-01', 'assigned', %s, 2) RETURNING task_id::text",
                             (failed["task_id"],)).fetchone()[0]
    owner_sql.execute("INSERT INTO hq.task_dispatches (tenant_id, task_id, agent_id, brief, requested_by, kind) VALUES"
                      " ('alpha', %s, 'mizan', 'b', 'agent:main', 'work')", (work,))
    owner_sql.execute("SET session_replication_role = origin")
    res = ok(hq.dispatcher(f"{P}/tasks/dispatch", {"limit": 20}))
    by_task = {x["task_id"]: (x["status"], x["reason"]) for x in res["results"]}
    assert by_task[audit_t["task_id"]] == ("woken", None) and by_task[work] == ("blocked", "parent_not_live")
    assert [b["agentId"] for b in sent] == ["miyar"]


def test_the_digest_carries_no_count_of_other_tenants(hq, hq_db):
    """Third review: `main_last_hour` (main's creations in ALL tenants) sat in each tenant's trail, readable by an overseer of that tenant."""
    seed(hq)
    ok(dlg(hq, "alpha", "mizan"))
    ok(dlg(hq, "beta", "rawaj"))
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as c:
        rows = c.execute("SELECT tenant_id, detail FROM hq.audit_events WHERE action LIKE 'task.main_%%' ORDER BY seq").fetchall()
    assert [r[0] for r in rows] == ["alpha", "beta"] and all("main_last_hour" not in r[1] for r in rows)
    assert [r[1]["last_hour"] for r in rows] == [1, 1]                                          # per-tenant numbers stay


def test_the_0018_rollback_block_restores_the_0017_schema(tmp_path):
    """The rollback block of 0018 leaves the hq schema exactly as 0017 left it (pg_dump --schema-only), and 0018 re-applies."""
    import re
    import shutil
    import subprocess

    from app.db.migrate import migrate
    from app.hq.migrate import HQ_MIGRATIONS_DIR, migrate_hq
    from tests import pg_support

    if shutil.which("pg_dump") is None:
        pytest.skip("pg_dump not installed")
    old = tmp_path / "upto_0017"
    old.mkdir()
    for f in HQ_MIGRATIONS_DIR.glob("*.sql"):
        if f.name[:4] <= "0017":
            shutil.copy(f, old / f.name)
    body = (HQ_MIGRATIONS_DIR / "0018_hq_round5_top_level_caps_explicit_shares.sql").read_text()
    block = re.search(r"-- ROLLBACK-BEGIN.*?\n(.*?)-- ROLLBACK-END", body, re.S).group(1)
    down = "\n".join(line[5:] if line.startswith("--   ") else "" for line in block.splitlines())

    def dump(dsn):
        out = subprocess.run(["pg_dump", "--schema-only", "--schema=hq", "--no-owner", dsn], capture_output=True, text=True, check=True).stdout
        return [ln for ln in out.splitlines() if not ln.startswith(("\\restrict", "\\unrestrict"))]

    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            migrate(c)
            migrate_hq(c, old)
            before = dump(dsn)
            assert migrate_hq(c) == ["0018"]
            with c.transaction():
                c.execute(down)
            assert dump(dsn) == before
            assert migrate_hq(c) == ["0018"]
    finally:
        next(gen, None)


def test_helper_functions_are_no_oracle_for_other_agents(hq, hq_db, owner_sql):
    """Review L6: hq.main_creation_held was executable by every agent and told them other tenants' kill switches / holds; the caps table
    was readable by every agent."""
    seed(hq)
    caps(hq, "beta", 3, 3)
    ok(hq.owner(f"{P}/kill-switch", {"scope": "tenant:beta", "active": True, "reason": "x"}))
    for sql in ("SELECT hq.main_creation_held('beta', NULL)", "SELECT hq.tasks_main_creation_guard()", "SELECT hq.tasks_main_creation_digest()"):
        with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(sql)
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as c:
        assert c.execute("SELECT * FROM hq.top_level_caps").fetchall() == []
        assert c.execute("SELECT hq.task_chain_blocker('alpha', gen_random_uuid())").fetchone()[0] is None
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        assert sorted(r[0] for r in c.execute("SELECT scope FROM hq.top_level_caps")) == ["*", "beta"]
    rows = owner_sql.execute("SELECT p.oid::regprocedure::text FROM pg_proc p WHERE p.pronamespace = 'hq'::regnamespace AND p.proname IN"
                             " ('main_creation_held', 'tasks_main_creation_guard', 'tasks_main_creation_digest')"
                             " AND (has_function_privilege('safwan_app', p.oid, 'EXECUTE') OR has_function_privilege('public', p.oid, 'EXECUTE'))").fetchall()
    assert rows == []


# ══════════════════════════════════ decision 2: explicit shares ══════════════════════════════════════════════════════════════
def tree(hq, agent, parent=None, tenant="alpha", title="Tree task", kind=None):
    body = {"tenant_id": tenant, "title": title, "idempotency_key": "k-" + uuid.uuid4().hex, "assignee": agent}
    if parent:
        body["parent_task_id"] = parent["task_id"]
    if kind:
        body["kind"] = kind
    t = ok(hq.owner(f"{P}/tasks", body))["task"]
    start(hq, t, tenant)
    return t, bind(hq, t)


def note(hq, agent, key, title, idem=None, **kw):
    return hq.agent(agent, f"{P}/notes/put", {"session_key": key, "title": title, "content": f"content of {title}",
                                              "idempotency_key": idem or "nt-" + uuid.uuid4().hex[:16], **kw}, auto_session=False)


def art(hq, agent, key, filename, content="# x\n", idem=None, **kw):
    return hq.agent(agent, f"{P}/artifacts/put", {"session_key": key, "filename": filename, "media_type": "text/markdown", "content": content,
                                                  "idempotency_key": idem or "ar-" + uuid.uuid4().hex[:16], **kw}, auto_session=False)


def titles(hq, agent, key, **kw):
    return sorted(n["title"] for n in ok(hq.agent(agent, f"{P}/notes/list", {"session_key": key, **kw}, auto_session=False))["notes"])


@pytest.fixture
def family(hq):
    seed(hq)
    parent, kp = tree(hq, "mimar", title="parent")
    a, ka = tree(hq, "mizan", parent=parent, title="child a")
    b, kb = tree(hq, "mimar", parent=parent, title="child b")
    other, ko = tree(hq, "mizan", title="other tree")
    return {"p": (parent, kp), "a": (a, ka), "b": (b, kb), "o": (other, ko)}


def test_default_isolation_is_unchanged_and_an_explicit_share_reaches_the_subtree(hq, family, owner_sql):
    (parent, kp), (a, ka), (b, kb), (other, ko) = family["p"], family["a"], family["b"], family["o"]
    ok(note(hq, "mizan", ka, "private a"))
    r = ok(note(hq, "mizan", ka, "shared a", share_task_id=parent["task_id"]))
    assert r["note"]["share_task_id"] == parent["task_id"]
    ok(note(hq, "mizan", ka, "self shared a", share_task_id=a["task_id"]))                   # sharing with itself = the default reach
    assert titles(hq, "mimar", kb) == ["shared a"]                                           # the sibling: only the explicit share
    assert titles(hq, "mimar", kp) == ["private a", "self shared a", "shared a"]              # the parent: as before
    assert titles(hq, "mizan", ko) == []                                                     # another tree: nothing
    listed = ok(hq.agent("mimar", f"{P}/notes/list", {"session_key": kb}, auto_session=False))["notes"]
    assert [n["share_task_id"] for n in listed] == [parent["task_id"]]
    # artifacts: per version; the sibling sees only the shared version, `list` names the newest visible one
    ok(art(hq, "mizan", ka, "plan.md", content="# v1 shared\n", share_task_id=parent["task_id"]))
    ok(art(hq, "mizan", ka, "plan.md", content="# v2 private\n"))
    got = ok(hq.agent("mimar", f"{P}/artifacts/get", {"session_key": kb, "task_id": a["task_id"], "filename": "plan.md"}, auto_session=False))
    assert got["content"] == "# v1 shared\n" and got["artifact"]["version"] == 1 and got["artifact"]["share_task_id"] == parent["task_id"]
    lst = ok(hq.agent("mimar", f"{P}/artifacts/list", {"session_key": kb, "task_id": a["task_id"]}, auto_session=False))["artifacts"]
    assert [(x["filename"], x["version"]) for x in lst] == [("plan.md", 1)]
    own = ok(hq.agent("mizan", f"{P}/artifacts/get", {"session_key": ka, "filename": "plan.md"}, auto_session=False))
    assert own["artifact"]["version"] == 2 and own["artifact"]["share_task_id"] is None
    nf = hq.agent("mimar", f"{P}/artifacts/get", {"session_key": kb, "task_id": a["task_id"], "filename": "plan.md", "version": 2}, auto_session=False)
    assert rc(nf) == (404, "artifact_not_found")
    assert ok(hq.agent("mizan", f"{P}/artifacts/list", {"session_key": ko, "task_id": a["task_id"]}, auto_session=False))["artifacts"] == []
    # audited with the share target
    ev = owner_sql.execute("SELECT detail FROM hq.audit_events WHERE action = 'note.put' ORDER BY seq").fetchall()
    assert [e[0]["share_task"] for e in ev] == [None, parent["task_id"], a["task_id"]]
    assert [e[0]["share_task"] for e in owner_sql.execute("SELECT detail FROM hq.audit_events WHERE action = 'artifact.put' ORDER BY seq")] == \
        [parent["task_id"], None]
    # the owner sees everything, with the share target
    alln = ok(hq.owner(f"{P}/notes/list", {"tenant_id": "alpha"}))["notes"]
    assert {n["title"]: n["share_task_id"] for n in alln}["shared a"] == parent["task_id"]


def test_a_share_target_outside_the_own_chain_is_a_missing_task(hq, family, owner_sql):
    (parent, kp), (a, ka), (b, kb), (other, ko) = family["p"], family["a"], family["b"], family["o"]
    beta_t, _ = tree(hq, "rawaj", tenant="beta", title="beta task")
    bodies = set()
    for target in (b["task_id"], other["task_id"], beta_t["task_id"], str(uuid.uuid4())):              # sibling, other tree, other tenant, none
        for r in (note(hq, "mizan", ka, "x", share_task_id=target), art(hq, "mizan", ka, "x.md", share_task_id=target)):
            assert rc(r) == (404, "share_task_not_found")
            bodies.add(r.content)
    assert len(bodies) == 1                                                                  # byte-identical: no existence oracle
    assert owner_sql.execute("SELECT count(*) FROM hq.notes").fetchone()[0] == 0
    assert owner_sql.execute("SELECT count(*) FROM hq.artifacts").fetchone()[0] == 0
    refusals = owner_sql.execute("SELECT tenant_id FROM hq.audit_events WHERE outcome = 'refused:share_task_not_found'").fetchall()
    assert len(refusals) == 8 and {r[0] for r in refusals} == {"alpha"}                      # attributed to the BOUND tenant only
    # a child of the writer is not in its chain either (a share goes UP to a common ancestor, never down): the parent shares with its child
    assert rc(note(hq, "mimar", kp, "down", share_task_id=a["task_id"])) == (404, "share_task_not_found")


def test_shares_never_cross_trust_domains(hq, family, owner_sql, hq_db):
    (parent, kp), (a, ka), (b, kb), _ = family["p"], family["a"], family["b"], family["o"]
    ev, km = tree(hq, "miyar", parent=parent, title="evidence", kind="evidence_request")
    assert rc(note(hq, "miyar", km, "td-b to td-a parent", share_task_id=parent["task_id"])) == (404, "share_task_not_found")
    ok(note(hq, "miyar", km, "td-b own"))
    ok(note(hq, "mizan", ka, "td-a shared", share_task_id=parent["task_id"]))
    assert titles(hq, "miyar", km) == ["td-b own"]                                           # in the parent's subtree, but TD-B: nothing of TD-A
    assert "td-b own" not in titles(hq, "mimar", kp)
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as c:
        assert [r[0] for r in c.execute("SELECT title FROM hq.notes ORDER BY note_id")] == ["td-b own"]


def test_shares_in_raw_sql_rls_and_immutability(hq, family, owner_sql, hq_db):
    (parent, kp), (a, ka), (b, kb), (other, ko) = family["p"], family["a"], family["b"], family["o"]
    ok(note(hq, "mizan", ka, "private a"))
    ok(note(hq, "mizan", ka, "shared a", share_task_id=parent["task_id"]))
    ok(art(hq, "mizan", ka, "s.md", share_task_id=parent["task_id"]))
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as c:                    # mimar holds bindings to parent and b
        assert sorted(r[0] for r in c.execute("SELECT title FROM hq.notes")) == ["private a", "shared a"]
    ok(hq.owner(f"{P}/sessions/unbind", {"binding_id": ok(hq.agent("mimar", f"{P}/sessions/binding", {"agent_id": "mimar", "session_key": kp},
                                                                 auto_session=False))["binding_id"]}))
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as c:                    # only b (a's sibling) is left: the share only
        assert [r[0] for r in c.execute("SELECT title FROM hq.notes")] == ["shared a"]
        assert [r[0] for r in c.execute("SELECT filename FROM hq.artifacts")] == ["s.md"]
        assert c.execute("SELECT hq.task_scope_visible('alpha', %s, NULL), hq.task_scope_visible('alpha', %s, %s)",
                         (a["task_id"], a["task_id"], parent["task_id"])).fetchone() == (False, True)
        # a share target that is not in the row's own chain is not honoured even if stored (re-asserted in RLS)
        assert c.execute("SELECT hq.task_scope_visible('alpha', %s, %s)", (other["task_id"], parent["task_id"])).fetchone()[0] is False
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as c:
        c.execute("SAVEPOINT s")
        # the definer refuses a foreign share target and the 0013 signature is no longer executable
        with pytest.raises(psycopg.Error, match="share task not found"):
            c.execute("SELECT * FROM hq.note_put('alpha', %s, 't', 'c', %s, 'direct-share-01', %s)",
                      (a["task_id"], hashlib.sha256(b"c").hexdigest(), b["task_id"]))
        c.execute("ROLLBACK TO s")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT * FROM hq.note_put('alpha', %s, 't', 'c', %s, 'direct-share-02')", (a["task_id"], hashlib.sha256(b"c").hexdigest()))
    for sql in ("UPDATE hq.notes SET share_task_id = NULL", "UPDATE hq.artifacts SET share_task_id = NULL"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):                            # append-only: the table owner cannot either
            owner_sql.execute(sql)
        with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(sql)


def test_the_share_target_is_part_of_the_idempotent_request(hq, family):
    (parent, kp), (a, ka) = family["p"], family["a"]
    first = ok(note(hq, "mizan", ka, "same", idem="nt-share-idem-01", share_task_id=parent["task_id"]))
    again = ok(note(hq, "mizan", ka, "same", idem="nt-share-idem-01", share_task_id=parent["task_id"]))
    assert again["created"] is False and again["note"]["note_id"] == first["note"]["note_id"]
    assert rc(note(hq, "mizan", ka, "same", idem="nt-share-idem-01")) == (409, "idempotency_key_reused_with_different_request")
    ok(art(hq, "mizan", ka, "i.md", idem="ar-share-idem-01"))
    assert rc(art(hq, "mizan", ka, "i.md", idem="ar-share-idem-01", share_task_id=parent["task_id"])) == \
        (409, "idempotency_key_reused_with_different_request")
    assert hq.agent("mizan", f"{P}/notes/put", {"session_key": ka, "title": "t", "content": "c", "idempotency_key": "nt-share-bad-01",
                                                "share_task_id": "not-a-uuid"}, auto_session=False).status_code == 422


def test_parallel_top_level_creations_never_exceed_the_cap(hq, hq_db, owner_sql):
    """Raw SQL as main from 8 connections at once: the trigger counts under one advisory lock, so exactly `per_hour` pass."""
    from concurrent.futures import ThreadPoolExecutor

    seed(hq)
    caps(hq, "beta", 10, 3)

    def one(i):
        try:
            with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
                c.execute("INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, idempotency_key, state) VALUES"
                          " ('beta', 'raw', 'rawaj', 'agent:main', %s, 'assigned')", (f"raw-par-{i:04d}",))
            return "ok"
        except psycopg.Error as exc:
            return exc.sqlstate

    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(one, range(8)))
    assert res.count("ok") == 3 and set(res) - {"ok"} == {"HQ429"}
    assert owner_sql.execute("SELECT count(*) FROM hq.tasks WHERE tenant_id = 'beta' AND origin = 'main_top_level'").fetchone()[0] == 3
