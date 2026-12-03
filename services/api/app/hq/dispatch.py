"""Phase 3, organisational operation (HQ track 0010): delegation, the control plane's wake-up dispatcher, task reports.

  POST /tasks/delegate   BASHT (`main`, TD-A coordinator) or the owner: create an ASSIGNED task for a specialist with a written brief
                         (idempotent by key). It does NOT wake anyone: the task waits for the dispatcher. BASHT can never delegate to
                         an overseer (miyar / haseen) or to itself — the oversight path stays owner-only (R4 L5).
  POST /tasks/dispatch   OWNER principal only (the BASHT app's scheduled dispatcher): for each pending delegation, re-check the gates
                         at wake-up time — task still assigned / in progress, agent readiness, oversight holds and kill switches
                         (hq.preflight), and the quota sentinel for a `task` run — then bind a fresh `hook:hq:` session to exactly
                         that task (hq.bind_session, owner-only since 0002) and POST the gateway's /hooks/agent for the agent's trust
                         domain (deliver=false). A gate that is closed leaves the delegation pending with the reason (it is retried
                         by the next sweep); a gateway refusal counts an attempt (failed after 5).
  POST /tasks/report     the ASSIGNEE, from its bound session only: the result (summary + artifact references + outcome). A
                         `completed` report moves an in-progress task to `review`, where BASHT (or the owner) closes it.
  POST /tasks/reports    owner, BASHT (tenants it can read) or the assignee: the reports of a task, oldest first.
"""
from __future__ import annotations

import json
import os
import secrets
import urllib.error
import urllib.request
from typing import Any, Callable
from uuid import UUID

import psycopg

from .auth import Principal

NOT_DELEGABLE_BY_MAIN = ("main", "miyar", "haseen")
OVERSEERS = ("miyar", "haseen")
DELEGATION_KINDS = ("work", "audit_request")
WAKEABLE_READINESS = ("active", "restricted", "lab")
MAX_ATTEMPTS = 5
HOOK_TIMEOUT_S = 5


def _err(status: int, code: str, **extra: Any):
    from .store import HQError
    return HQError(status, code, **extra)


def _coordinator(p: Principal) -> bool:
    return p.is_owner or (p.is_gateway_agent and p.gateway == "TD-A" and p.agent_id == "main")


def delegate(conn: psycopg.Connection, p: Principal, *, tenant: str, title: str, assignee: str, brief: str, idempotency_key: str,
             parent_task_id: UUID | None = None, kind: str = "work") -> dict:
    """kind `work`: a specialist (never main / miyar / haseen when BASHT delegates). kind `audit_request` (Phase 4): BASHT's
    administrative authority to ASSIGN an audit / inspection to miyar or haseen; the overseer alone (or the owner) then moves it
    and writes its judgment as an append-only report (migrations_hq/0011 tasks_audit_independence_guard)."""
    from .store import _all, _one, audit, create_task

    if not _coordinator(p):
        raise _err(403, "owner_or_coordinator_only", tenant=tenant)
    if kind not in DELEGATION_KINDS:
        raise _err(422, "delegation_kind_invalid", tenant=tenant)
    if kind == "audit_request":
        if assignee not in OVERSEERS:
            raise _err(422, "audit_request_goes_to_oversight", tenant=tenant)
    elif not p.is_owner and assignee in NOT_DELEGABLE_BY_MAIN:
        raise _err(403, "not_delegable_by_main", tenant=tenant)
    # (C, owner decision 2026-12-02) BASHT has no session binding, so "the context it delegates from" is `parent_task_id`. A parent that
    # belongs to ANOTHER tenant makes this a cross-tenant delegation: the task is created PROPOSED for the owner (migrations_hq/0016) and
    # the dispatcher does not wake it until the owner accepts. Same-tenant parents, owner requests and parentless (top-level) delegations
    # keep working. EVERY task main creates or delegates counts against one hourly limit (store.main_creation_gate, called by
    # create_task AFTER the idempotency lookup, so an exact replay at the limit returns the existing task). Round 5 (owner decision 1):
    # parentless delegation stays allowed; every task main creates needs no hold / kill switch and a clean DLP scan of title + brief, and a
    # main-rooted one (anything but a cross-tenant proposal or work under a live owner-created parent) also WRITE access and room under
    # the per-tenant open and hourly caps (hq.top_level_caps); a parent must be live (409 parent_not_live). The database enforces all of
    # it except DLP (migrations_hq/0018).
    cross: tuple[str, UUID] | None = None
    create_parent = parent_task_id
    if not p.is_owner and parent_task_id is not None:
        homes = sorted(r["tenant_id"] for r in _all(conn, "SELECT tenant_id FROM hq.tasks WHERE task_id = %s AND hq.agent_can_access(tenant_id, 'read')",
                                                    (parent_task_id,)))
        if not homes:
            raise _err(404, "parent_not_found", tenant=tenant)
        if tenant not in homes:
            cross, create_parent = (homes[0], parent_task_id), None
    if cross is not None and kind == "audit_request":
        # an audit request is created `assigned` for the overseer (0011 tasks_insert); it is never an owner-gated proposal: refuse it
        # explicitly instead of letting the insert policy answer a bare 403 (round 4). Delegate it from a parent in the target tenant,
        # without a parent, or ask the owner.
        raise _err(422, "cross_tenant_audit_request_not_allowed", tenant=tenant)
    r = create_task(conn, p, tenant=tenant, title=title, idempotency_key=idempotency_key, assignee=assignee,
                    parent_task_id=create_parent, kind=kind, cross_tenant_origin=cross, texts={"title": title, "brief": brief},
                    via="delegate")
    task = r["task"]
    if not r["created"] and task["created_by"] != p.short_ref:
        # (third review) a replay that lands on a task the caller did not create (e.g. main reusing the owner's key) never attaches a
        # dispatch / brief to it: the key belongs to someone else's request
        raise _err(409, "idempotency_conflict", tenant=tenant)
    if (not r["created"] and not p.is_owner
            and _one(conn, "SELECT 1 AS x FROM hq.task_dispatches WHERE tenant_id = %s AND task_id = %s",
                           (tenant, task["task_id"])) is None):
        # (Codex, PR #78) the key names main's own task (e.g. made with POST /tasks) that has no dispatch yet: this "replay" attaches a NEW
        # brief, so it gets the same DLP scan as a fresh delegation BEFORE the dispatch row exists (create_task scanned nothing on the
        # replay). A genuine replay (dispatch already there, same brief) attaches nothing and stays unscanned.
        from .cp_tools import dlp_check
        dlp_check(conn, p, tenant, {"title": title, "brief": brief}, route="task_top_level" if task["origin"] else "task_main")
    conn.execute("INSERT INTO hq.task_dispatches (tenant_id, task_id, agent_id, brief, requested_by, kind, reason) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                 " ON CONFLICT (tenant_id, task_id) DO NOTHING", (tenant, task["task_id"], assignee, brief.strip(), p.short_ref, kind,
                                                                  "awaiting_owner_acceptance" if task["owner_gate"] else None))
    d = _one(conn, "SELECT status, reason, attempts, brief FROM hq.task_dispatches WHERE tenant_id = %s AND task_id = %s",
             (tenant, task["task_id"]))
    if d is not None and d.pop("brief") != brief.strip():
        raise _err(409, "idempotency_key_reused_with_different_request", tenant=tenant)     # P3-R M6: never silently drop a new brief
    if r["created"]:
        audit(conn, p, "task.delegate", "proposed" if cross else "pending", tenant=tenant, task=task["task_id"],
              detail={"assignee": assignee, "kind": kind, **({"top_level": True} if not p.is_owner and parent_task_id is None else {})})
        if cross:
            detail = {"origin_tenant": cross[0], "origin_task": str(cross[1]), "target_tenant": tenant, "assignee": assignee, "kind": kind,
                      "notify_owner": True}
            audit(conn, p, "task.delegate_cross_tenant", "proposed", tenant=tenant, task=task["task_id"], detail=detail)
            audit(conn, p, "task.delegate_cross_tenant", "proposed_outbound", tenant=cross[0], task=cross[1], detail=detail)
    return {"created": r["created"], "task": task, "dispatch": d, "needs_owner_acceptance": task["owner_gate"] is not None}


def _hook_target(gateway: str) -> tuple[str | None, str | None]:
    suffix = "TDA" if gateway == "TD-A" else "TDB"
    return os.environ.get(f"HQ_HOOKS_URL_{suffix}"), os.environ.get(f"HQ_HOOKS_TOKEN_{suffix}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """P3-R M2: a redirect would re-send the hooks bearer to another location: refuse it (counted as a gateway failure)."""
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def _http_post(url: str, token: str, body: dict) -> tuple[int, str]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=HOOK_TIMEOUT_S) as r:                      # noqa: S310 - owner-configured gateway URL
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, "http_error"
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, "unreachable"


SENDER: Callable[[str, str, dict], tuple[int, str]] = _http_post     # replaced in tests


def _message(row: dict) -> str:
    if row.get("kind") == "audit_request":
        return (f"BASHT HQ audit request {row['task_id']} (tenant {row['tenant_id']}) assigned by BASHT: {row['title']}\n\n"
                f"Scope:\n{row['brief']}\n\n"
                "BASHT assigns the audit; the judgment is yours alone. Inspect with your own read-only tools, record findings with "
                "your oversight tools (raise a finding / hold as your policy requires: they go to the owner, not to BASHT), and hand "
                "the audit result back with hq__task_report. Nobody but you or the owner can close, cancel or reassign this request.")
    return (f"BASHT HQ task {row['task_id']} (tenant {row['tenant_id']}) delegated by BASHT: {row['title']}\n\n"
            f"Brief:\n{row['brief']}\n\n"
            "Work only on this task. Update its status with hq__task_update, hand your result back with hq__task_report "
            "(outcome completed / partial / blocked / needs_owner). Ask BASHT through the report if anything is unclear; "
            "never act outside your permissions.")


def dispatch_pending(conn: psycopg.Connection, p: Principal, *, limit: int = 20) -> dict:
    from . import quota as quota_mod
    from .store import _all, audit, bind_session, preflight_reasons, require_owner  # noqa: F401

    if not (p.is_owner or p.is_dispatcher):                            # Phase 4 M9: the dispatcher's own identity (owner kept
        require_owner(p)                                               # for a manual sweep from the app)
    # (round 4) a `proposed` task (an owner-gated cross-tenant delegation) is not even looked at: it would be re-marked every sweep and fill
    # the batch with no-ops. Its dispatch stays pending (reason awaiting_owner_acceptance from the delegation) and is picked up by the first
    # sweep after the owner accepts it. (Round 5 review) the same for a task whose ANCESTOR chain holds a proposed task (since 0018 no task can
    # be created under a proposed parent, so this is belt and braces); main's task under a finished (done / failed / cancelled) ancestor is
    # never woken: its dispatch is blocked for good (`parent_not_live`). hq.task_chain_blocker, migrations_hq/0018.
    rows = _all(conn, "SELECT d.tenant_id, d.task_id, d.agent_id, d.brief, d.attempts, d.kind, t.title, t.state, t.assignee, t.created_by,"
                      " d.requested_by, a.trust_domain, a.readiness, hq.task_chain_blocker(d.tenant_id, d.task_id) AS chain"
                      " FROM hq.task_dispatches d JOIN hq.tasks t USING (tenant_id, task_id) JOIN hq.agents a ON a.agent_id = d.agent_id"
                      " WHERE d.status = 'pending' AND t.state <> 'proposed' AND hq.task_chain_blocker(d.tenant_id, d.task_id) IN ('live', 'terminal')"
                      " ORDER BY d.updated_at LIMIT %s FOR UPDATE OF d SKIP LOCKED", (limit,))
    out = []
    for r in rows:
        key = (r["tenant_id"], r["task_id"])

        def mark(status: str, reason: str | None, session_key: str | None = None, attempt: bool = False) -> None:
            # session_key is not readable by the runtime role (migrations_hq/0017): set it only with the wake-up, never read it back
            sets = "status = %s, reason = %s, attempts = attempts + %s, updated_at = now()" + (", session_key = %s" if session_key else "")
            conn.execute(f"UPDATE hq.task_dispatches SET {sets} WHERE tenant_id = %s AND task_id = %s",
                         (status, reason, 1 if attempt else 0, *((session_key,) if session_key else ()), *key))
            out.append({"tenant_id": key[0], "task_id": str(key[1]), "agent_id": r["agent_id"], "status": status, "reason": reason})

        n_before = len(out)
        try:
            with conn.transaction():                                   # P3-R H3: one row's failure never aborts the sweep
                _dispatch_one(conn, p, r, mark, audit, bind_session, preflight_reasons, quota_mod)
        except Exception as exc:  # noqa: BLE001 - any per-row failure is recorded on that row only
            del out[n_before:]                                         # its savepoint was rolled back
            code = getattr(exc, "code", None) or type(exc).__name__
            with conn.transaction():
                mark("failed" if r["attempts"] + 1 >= MAX_ATTEMPTS else "pending", f"error:{code}"[:200], None, attempt=True)
    return {"processed": len(out), "results": out}


def _dispatch_one(conn, p, r, mark, audit, bind_session, preflight_reasons, quota_mod) -> None:  # noqa: ANN001
    if True:  # (kept indented as one block: the gates in wake-up order)
        if r["state"] == "proposed":                                    # a cross-tenant delegation waits for the OWNER (migrations_hq/0016)
            mark("pending", "awaiting_owner_acceptance")
            return
        if r["state"] not in ("assigned", "in_progress"):
            mark("cancelled", f"task_{r['state']}")
            return
        # (round 5 review C6 + third review) the anchor ended: main's work under it, or a wake-up main asked for, is never woken
        # kind `work` only, the creation rule's mirror: main's audit request (allowed under a finished task) is woken (Codex, PR #78)
        if r.get("chain") == "terminal" and r.get("kind") == "work" and "agent:main" in (r.get("created_by"), r.get("requested_by")):
            mark("blocked", "parent_not_live")                          # permanent: a finished task never comes back
            audit(conn, p, "task.dispatch", "blocked", tenant=r["tenant_id"], task=r["task_id"],
                  detail={"agent": r["agent_id"], "reason": "parent_not_live"})
            return
        if r["assignee"] != r["agent_id"]:                              # P3-R H3: reassigned after delegation
            mark("cancelled", "reassigned")
            return
        if r["readiness"] not in WAKEABLE_READINESS or r["trust_domain"] is None:
            mark("blocked", f"agent_readiness_{r['readiness']}")
            return
        stops = preflight_reasons(conn, r["agent_id"], r["tenant_id"], r["task_id"])
        if r.get("kind") == "audit_request":
            # P4 review M4: an audit is never starved by other agents' spend (the shared budget cap); holds and kill switches still apply
            stops = [x for x in stops if x != "budget_exhausted"]
        if stops:
            mark("pending", "gate:" + ",".join(sorted(stops))[:200])                 # a hold / kill switch: retried next sweep
            return
        q = quota_mod.route(conn, p, agent_id=r["agent_id"], run_kind="task")
        if q["action"] in ("defer", "deny"):
            mark("pending", f"quota:{q['reason']}"[:200])
            return
        url, token = _hook_target(r["trust_domain"])
        if not url or not token:
            mark("pending", "hooks_not_configured")
            return
        # fixed per dispatch: a re-wake (retry, or a sweep whose commit failed after the hook was sent) reuses the SAME bound persistent
        # session (bind_session is idempotent for the same task). Round 4 (A): `hook:hq:<20 hex of the task id>-<32 hex random nonce of
        # the dispatch row>`: NOT derivable from the task id; only the dispatcher (and owner) can read it (migrations_hq/0017), and the
        # database refuses a dispatcher binding with any other key.
        session_key = conn.execute("SELECT hq.dispatch_session_key(%s, %s)", (r["tenant_id"], r["task_id"])).fetchone()[0]
        # P4 review M6: an audit may take longer than an hour: its binding lives 24 h (the SQL maximum)
        bind_session(conn, p, agent_id=r["agent_id"], session_key=session_key, tenant=r["tenant_id"], task_id=r["task_id"],
                     ttl_seconds=86400 if r.get("kind") == "audit_request" else None,
                     gateway=r["trust_domain"])
        status, why = SENDER(url, token, {"agentId": r["agent_id"], "sessionKey": session_key, "message": _message(r),
                                          "deliver": False, "name": "BASHT HQ",
                                          # without it OpenClaw runs the hook in an isolated cron session (agent:<id>:cron:…), which the
                                          # basht-hq run guard refuses (NOT_A_TASK_SESSION); persistent keeps the bound `agent:<id>:hook:hq:…`
                                          "sessionMode": "persistent"})
        if 200 <= status < 300:
            mark("woken", None, session_key)
            audit(conn, p, "task.dispatch", "woken", tenant=r["tenant_id"], task=r["task_id"], detail={"agent": r["agent_id"]})
        else:
            failed = r["attempts"] + 1 >= MAX_ATTEMPTS
            mark("failed" if failed else "pending", f"gateway_{status or why}", None, attempt=True)
            audit(conn, p, "task.dispatch", "failed" if failed else "retry", tenant=r["tenant_id"], task=r["task_id"],
                  detail={"agent": r["agent_id"], "gateway_status": status, "why": why})


def submit_report(conn: psycopg.Connection, p: Principal, *, tenant: str, task_id: UUID, summary: str, artifacts: list[str],
                  outcome: str) -> dict:
    from psycopg.types.json import Jsonb

    from .store import _one, _event, audit, transition_task

    if p.is_broker or p.is_owner:
        raise _err(403, "assignee_only", tenant=tenant, task=task_id)
    task = _one(conn, "SELECT assignee, state FROM hq.tasks WHERE tenant_id = %s AND task_id = %s AND hq.agent_can_access(tenant_id, 'read')",
                (tenant, task_id))
    if task is None:
        raise _err(404, "task_not_found", tenant=tenant, task=task_id)
    if task["assignee"] != p.agent_id:
        raise _err(403, "not_assignee", tenant=tenant, task=task_id)
    from .store import preflight_reasons
    stops = [x for x in preflight_reasons(conn, p.agent_id, tenant, task_id) if x.startswith(("oversight_hold", "kill_switch"))]
    if stops:                                                          # P3-R M7: a hold / kill switch placed after the wake-up applies
        raise _err(423, "held", tenant=tenant, task=task_id, reasons=sorted(stops))
    row = _one(conn, "INSERT INTO hq.task_reports (tenant_id, task_id, agent_id, summary, artifacts, outcome) VALUES (%s, %s, %s, %s, %s, %s)"
                     " RETURNING report_id, created_at", (tenant, task_id, p.agent_id, summary.strip(), Jsonb(artifacts), outcome))
    _event(conn, p, tenant, task_id, "report", {"outcome": outcome, "report_id": row["report_id"]})
    audit(conn, p, "task.report", outcome, tenant=tenant, task=task_id, detail={"report_id": row["report_id"], "artifacts": len(artifacts)})
    moved = None
    if outcome == "completed" and task["state"] == "in_progress":
        moved = transition_task(conn, p, tenant=tenant, task_id=task_id, to_state="review", note="report submitted")["state"]
    elif outcome == "needs_owner" and task["state"] in ("assigned", "in_progress"):
        moved = transition_task(conn, p, tenant=tenant, task_id=task_id, to_state="escalated", note="needs owner decision")["state"]
    return {"report_id": row["report_id"], "created_at": row["created_at"], "task_state": moved or task["state"]}


def list_reports(conn: psycopg.Connection, p: Principal, *, tenant: str, task_id: UUID) -> list[dict]:
    from .store import _all

    if p.is_broker:
        raise _err(403, "broker_route_forbidden", tenant=tenant)
    return _all(conn, "SELECT report_id, agent_id, summary, artifacts, outcome, created_at FROM hq.task_reports"
                      " WHERE tenant_id = %s AND task_id = %s ORDER BY report_id", (tenant, task_id))
