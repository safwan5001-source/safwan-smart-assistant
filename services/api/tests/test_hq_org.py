"""Phase 3: organisational operation through the control plane — BASHT manages and delegates, specialists collaborate within their
permissions, delegation chains are bounded (no loops), oversight stays independent (holds only the owner lifts), escalations reach
the owner, and the owner / BASHT see every agent's live operational state on one board. Real API, real Postgres, no model."""
import re
import uuid

from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, bind, code, ok, seed


def _task(hq, who, title, assignee=None, parent=None, tenant="alpha", kind=None, session_key=None):
    body = {"tenant_id": tenant, "title": title, "idempotency_key": "k-" + uuid.uuid4().hex[:16]}
    if session_key:
        body["session_key"] = session_key
    if assignee:
        body["assignee"] = assignee
    if parent:
        body["parent_task_id"] = parent
    if kind:
        body["kind"] = kind
    if who == "owner":
        return hq.owner(f"{P}/tasks", body)
    return hq.agent(who, f"{P}/tasks", body, auto_session=(who != "main"))     # specialists act only from a bound task session


def _move(hq, who, task, to, tenant="alpha", **kw):
    body = {"tenant_id": tenant, "task_id": task, "to_state": to, **kw}
    if who == "owner":
        return hq.owner(f"{P}/tasks/transition", body)
    return hq.agent(who, f"{P}/tasks/transition", body, auto_session=(who != "main"))


def _board(hq, who="owner"):
    r = hq.owner(f"{P}/org/status") if who == "owner" else hq.agent(who, f"{P}/org/status", auto_session=False)
    return r


def test_company_flow_delegation_collaboration_oversight_escalation_and_board(hq):
    seed(hq)
    # the owner gives BASHT a goal; BASHT (coordinator) splits it and assigns specialists (depth 1 -> 2)
    goal = ok(_task(hq, "owner", "Q4 closing package for alpha", assignee="main"))["task"]
    fin = ok(_task(hq, "main", "Reconcile Q4 receivables", assignee="mizan", parent=goal["task_id"]))["task"]
    assert fin["state"] == "assigned" and fin["delegation_depth"] == 2
    # bounded delegation: no third level (no delegation loops / chains)
    assert code(_task(hq, "main", "sub-sub", assignee="rawaj", parent=fin["task_id"])) == "delegation_depth_exceeded"
    # a specialist asks a colleague for help: a PROPOSAL that only BASHT (or the owner) accepts
    km = bind(hq, fin)                                                         # the CP wakes mizan on its task's session
    ask = ok(_task(hq, "mizan", "Need campaign revenue figures from marketing", assignee="rawaj", parent=goal["task_id"],
                   session_key=km))["task"]
    assert ask["state"] == "proposed"
    assert code(_move(hq, "rawaj", ask["task_id"], "assigned")) in ("only_owner_or_main_accept_proposals", "not_assignee", "session_binding_required")
    ok(_move(hq, "main", ask["task_id"], "assigned"))
    # specialists work only their own tasks
    ok(_move(hq, "mizan", fin["task_id"], "in_progress"))
    assert code(_move(hq, "rawaj", fin["task_id"], "review")) in ("not_assignee", "session_binding_required")
    # independent oversight: miyar holds mizan; BASHT cannot lift it, only the owner
    hold = ok(hq.agent("miyar", f"{P}/oversight/holds", {"scope_kind": "agent", "agent_id": "mizan", "reason": "receivable variance",
                                                          "evidence_refs": ["audit:sample-1"], "ttl_seconds": 3600}, auto_session=False))
    hold_id = hold.get("hold", hold).get("hold_id")
    assert code(hq.agent("main", f"{P}/oversight/holds/lift", {"hold_id": hold_id, "reason": "x"}, auto_session=False)) is not None
    # escalation to the owner
    ok(_move(hq, "mizan", fin["task_id"], "escalated", note="held by audit; need owner decision"))
    board = ok(_board(hq))
    row = {a["agent_id"]: a for a in board["agents"]}
    assert "escalated_waiting_owner" in row["mizan"]["flags"] and "held_by_oversight" in row["mizan"]["flags"]
    assert row["mizan"]["operational"] in ("held", "target") and row["main"]["class"] == "C0"
    assert any(e["task_id"] == fin["task_id"] for e in board["escalations"])
    assert board["unacked_alerts"], "the hold produced an owner alert"
    # BASHT sees the board as coordinator (no holds / alerts / budgets of others), specialists do not
    coord = ok(_board(hq, "main"))
    assert coord["viewer"] == "coordinator" and coord["unacked_alerts"] == [] and coord["kill_switches"] == []
    assert code(_board(hq, "mizan")) == "owner_or_coordinator_only"
    assert code(_board(hq, "miyar")) == "owner_or_coordinator_only"
    # the owner lifts the hold and resolves; the work completes and the board reflects it
    ok(hq.owner(f"{P}/oversight/holds/lift", {"hold_id": hold_id, "reason": "variance explained"}))
    ok(_move(hq, "owner", fin["task_id"], "in_progress"))
    ok(_move(hq, "mizan", fin["task_id"], "review"))
    ok(_move(hq, "main", fin["task_id"], "done"))
    row = {a["agent_id"]: a for a in ok(_board(hq))["agents"]}
    assert row["mizan"]["tasks"]["by_state"].get("done") == 1 and "held_by_oversight" not in row["mizan"]["flags"]
    # everything is on the task trail
    ev = ok(hq.owner(f"{P}/tasks/get", {"tenant_id": "alpha", "task_id": fin["task_id"]}))
    assert ev


def test_delegation_dispatch_wake_report_review_loop(hq, monkeypatch):
    """BASHT delegates with a brief; the CP dispatcher re-checks readiness / holds / quota at wake-up, binds a hook:hq: session to
    exactly that task and calls the gateway's /hooks/agent; the specialist works from that session, reports, BASHT closes."""
    from app.hq import dispatch

    seed(hq)
    sent = []
    status = {"code": 200}
    monkeypatch.setattr(dispatch, "SENDER", lambda url, token, body: (sent.append((url, token, body)) or (status["code"], "")))
    ok(hq.owner(f"{P}/agents/readiness", {"agent_id": "mizan", "readiness": "lab"}))
    d = lambda **kw: hq.agent("main", f"{P}/tasks/delegate", {"tenant_id": "alpha", "title": "Reconcile Q4 receivables",
                                                              "assignee": "mizan", "brief": "Match payments to invoices for Q4; list gaps.",
                                                              "idempotency_key": "dlg-" + uuid.uuid4().hex[:12], **kw}, auto_session=False)
    r = ok(d())
    task = r["task"]
    assert r["dispatch"]["status"] == "pending" and task["state"] == "assigned"
    # BASHT never delegates to an overseer or to itself
    assert code(d(assignee="miyar")) == "not_delegable_by_main"
    assert code(d(assignee="main")) == "not_delegable_by_main"
    # specialists cannot delegate or dispatch
    assert code(hq.agent("mizan", f"{P}/tasks/delegate", {"tenant_id": "alpha", "title": "x", "assignee": "rawaj", "brief": "x",
                                                         "idempotency_key": "dlg-" + uuid.uuid4().hex[:12]})) in ("owner_or_coordinator_only", "session_binding_required")
    assert code(hq.agent("main", f"{P}/tasks/dispatch", {}, auto_session=False)) == "owner_only"
    # gate 1: the gateway hook is not configured -> stays pending
    assert ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"][0]["reason"] == "hooks_not_configured"
    monkeypatch.setenv("HQ_HOOKS_URL_TDA", "http://127.0.0.1:9/hooks/agent")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDA", "lab-hooks-token-0123456789abcdef")
    # gate 2: an oversight hold on the agent -> stays pending, nothing is sent
    hold = ok(hq.agent("miyar", f"{P}/oversight/holds", {"scope_kind": "agent", "agent_id": "mizan", "reason": "pre-wake check",
                                                          "evidence_refs": ["audit:x"], "ttl_seconds": 3600}, auto_session=False))
    res = ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"][0]
    assert res["status"] == "pending" and res["reason"].startswith("gate:") and sent == []
    ok(hq.owner(f"{P}/oversight/holds/lift", {"hold_id": hold.get("hold", hold).get("hold_id"), "reason": "ok"}))
    # gate 3: quota — every pool exhausted -> deferred
    ok(hq.owner(f"{P}/quota/configure", {"pools": {"P1": {"allowed": False}, "P2": {"allowed": False}}}))
    assert ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"][0]["reason"].startswith("quota:")
    ok(hq.owner(f"{P}/quota/configure", {"pools": {"P1": {"allowed": True}, "P2": {"allowed": True}}}))
    # gateway refuses once -> retried; then woken with a fresh bound session
    status["code"] = 500
    assert ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"][0]["reason"] == "gateway_500"
    status["code"] = 200
    woke = ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"][0]
    assert woke["status"] == "woken"
    url, token, body = sent[-1]
    assert body["agentId"] == "mizan" and body["deliver"] is False and body["sessionKey"].startswith("hook:hq:")
    assert body["sessionMode"] == "persistent"          # else OpenClaw runs the wake in an isolated cron session the run guard refuses
    assert "Match payments to invoices" in body["message"] and task["task_id"] in body["message"]
    assert ok(hq.owner(f"{P}/tasks/dispatch", {}))["processed"] == 0                         # never woken twice
    # the specialist works from THAT session: status, then its report
    sk = body["sessionKey"]
    ok(hq.agent("mizan", f"{P}/tasks/transition", {"session_key": sk, "to_state": "in_progress"}, auto_session=False))
    rep = ok(hq.agent("mizan", f"{P}/tasks/report", {"session_key": sk, "summary": "3 gaps found: INV-1, INV-7, INV-9.",
                                                       "artifacts": ["daftra:report:aging-q4"], "outcome": "completed"}, auto_session=False))
    assert rep["task_state"] == "review"
    # another agent cannot report on it; BASHT reads the report and closes the task
    assert code(hq.agent("rawaj", f"{P}/tasks/report", {"session_key": sk, "summary": "x", "outcome": "completed"}, auto_session=False)) is not None
    reps = ok(hq.agent("main", f"{P}/tasks/reports", {"tenant_id": "alpha", "task_id": task["task_id"]}, auto_session=False))["reports"]
    assert [x["outcome"] for x in reps] == ["completed"]
    assert ok(hq.agent("main", f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": task["task_id"], "to_state": "done"},
                       auto_session=False))["state"] == "done"


def test_r_dispatch_sweep_isolation_reassignment_replay_and_holds(hq, monkeypatch, owner_sql):
    """P3-R H3 / M6 / M7: one bad delegation never blocks the others; a reassigned task is cancelled, not woken; a replayed delegate
    with a different brief is refused; a hold placed after the wake-up blocks the report; the session key is stable per task."""
    from app.hq import dispatch

    seed(hq)
    sent = []
    monkeypatch.setattr(dispatch, "SENDER", lambda url, token, body: (sent.append(body) or (200, "")))
    monkeypatch.setenv("HQ_HOOKS_URL_TDA", "http://127.0.0.1:9/hooks/agent")
    monkeypatch.setenv("HQ_HOOKS_TOKEN_TDA", "lab-hooks-token-0123456789abcdef")
    for a in ("mizan", "rawaj", "mimar"):
        ok(hq.owner(f"{P}/agents/readiness", {"agent_id": a, "readiness": "lab"}))
        ok(hq.owner(f"{P}/tenants/access", {"agent_id": a, "tenant_id": "alpha", "access": "write"}))
    key = "dlg-" + uuid.uuid4().hex[:12]
    dl = lambda assignee, brief="b", k=None: hq.agent("main", f"{P}/tasks/delegate", {"tenant_id": "alpha", "title": "t-" + assignee,
        "assignee": assignee, "brief": brief, "idempotency_key": k or ("dlg-" + uuid.uuid4().hex[:12])}, auto_session=False)
    a = ok(dl("mizan", k=key))["task"]
    assert code(dl("mizan", brief="a different brief", k=key)) == "idempotency_key_reused_with_different_request"   # M6
    b = ok(dl("rawaj"))["task"]
    c = ok(dl("mimar"))["task"]
    # reassign a's task to rawaj before the sweep; drop mimar's class row (an agent seeded after 0008 would have none)
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": a["task_id"], "to_state": "in_progress", "assignee": "rawaj"}))
    owner_sql.execute("DELETE FROM hq.quota_agent_classes WHERE agent_id = 'mimar'")
    res = {x["task_id"]: x for x in ok(hq.owner(f"{P}/tasks/dispatch", {}))["results"]}
    assert res[a["task_id"]]["status"] == "cancelled" and res[a["task_id"]]["reason"] == "reassigned"
    assert res[c["task_id"]]["status"] == "pending" and res[c["task_id"]]["reason"].startswith("error:")
    assert res[b["task_id"]]["status"] == "woken", res[b["task_id"]]["reason"]          # the others still woke (H3)
    sk = sent[-1]["sessionKey"]
    # round 4: hook:hq:<20 hex of the task id>-<32 hex random nonce> (not derivable from the task id), fixed per dispatch
    assert re.fullmatch("hook:hq:" + b["task_id"].replace("-", "")[:20] + "-[0-9a-f]{32}", sk), sk
    # M7: a hold placed after the wake-up blocks the report
    ok(hq.agent("rawaj", f"{P}/tasks/transition", {"session_key": sk, "to_state": "in_progress"}, auto_session=False))
    ok(hq.agent("haseen", f"{P}/oversight/holds", {"scope_kind": "task", "tenant_id": "alpha", "task_id": b["task_id"],
                                                    "reason": "check", "evidence_refs": ["e:1"], "ttl_seconds": 3600}, auto_session=False))
    r = hq.agent("rawaj", f"{P}/tasks/report", {"session_key": sk, "summary": "done", "outcome": "completed"}, auto_session=False)
    assert r.status_code == 423 and code(r) == "held"
