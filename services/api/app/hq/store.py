"""HQ control-plane operations. Every function runs inside `hq_transaction(conn, principal)` (app/hq/db.py).

Two layers of tenant isolation on every read: an explicit `hq.agent_can_access(tenant_id, ...)` predicate in the SQL text here,
and the row-level security policies of migrations_hq/0001 underneath (a query that forgot the predicate still sees nothing of
another tenant). Authority rules are checked here first (clear 403s) and again by the database (policies, triggers, SECURITY
DEFINER functions reading the verified principal).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .auth import OVERSIGHT_AGENTS, Principal

HOLD_TTL_DEFAULT = 4 * 3600
HOLD_TTL_MAX = 24 * 3600
APPROVAL_TTL_DEFAULT = 15 * 60
APPROVAL_TTL_MAX = 24 * 3600
EFFECT_MAX_ATTEMPTS = 3
TDA_EXECUTING_STATES = ("assigned", "in_progress", "awaiting_approval", "effect_pending")
ALERT_THRESHOLDS = (50, 80, 100)


class HQError(Exception):
    """A refusal. The router maps it to an HTTP status and writes a `refused:<code>` audit event in a fresh transaction."""

    def __init__(self, status: int, code: str, *, tenant: str | None = None, task: UUID | None = None, **extra: Any) -> None:
        super().__init__(code)
        self.status, self.code, self.tenant, self.task, self.extra = status, code, tenant, task, extra


# ── helpers ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _plain(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, UUID):
        return str(v)
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).isoformat()
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    return v


def _one(conn: psycopg.Connection, sql: str, params: Any = None) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
    return _plain(row) if row is not None else None


def _all(conn: psycopg.Connection, sql: str, params: Any = None) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return [_plain(r) for r in cur.fetchall()]


def digest_of(payload: Any) -> str:
    """sha256 of the canonical JSON of a payload (sorted keys, no whitespace, UTF-8) - what brokers bind approvals to."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def effect_key(agent_id: str, task_id: UUID | str, step: str, payload_digest: str) -> str:
    """idempotency_key = sha256(agent_id|task_id|step|payload_digest). The database enforces the same derivation (CHECK)."""
    return hashlib.sha256(f"{agent_id}|{UUID(str(task_id))}|{step}|{payload_digest}".encode()).hexdigest()


def audit(conn: psycopg.Connection, p: Principal, action: str, outcome: str, *, tenant: str | None = None,
          task: UUID | str | None = None, risk: str | None = None, digest: str | None = None, effect: UUID | str | None = None,
          detail: dict | None = None) -> int:
    row = conn.execute(
        "SELECT hq.audit_append(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (p.short_ref, p.gateway, p.agent_id, tenant, task, action, risk, digest, outcome[:60], effect, Jsonb(detail or {})),
    ).fetchone()
    return row[0]


def require_owner(p: Principal) -> None:
    if not p.is_owner:
        raise HQError(403, "owner_only")


def require_executor(p: Principal) -> None:
    """Effectful machinery is for TD-A agents (the broker/plugin acting for them). The owner decides; overseers only observe."""
    if p.is_owner:
        raise HQError(403, "owner_does_not_execute")
    if p.gateway != "TD-A":
        raise HQError(403, "oversight_has_no_execution_powers")


def require_oversight_reader(p: Principal) -> None:
    if not (p.is_owner or p.is_overseer):
        raise HQError(403, "oversight_endpoint_forbidden")


def _tenant_access(conn: psycopg.Connection, tenant: str, level: str) -> bool:
    return bool(conn.execute("SELECT hq.agent_can_access(%s, %s)", (tenant, level)).fetchone()[0])


def require_tenant(conn: psycopg.Connection, tenant: str, level: str = "read") -> None:
    # Same refusal whether the tenant exists or not: no existence oracle across tenants.
    if not _tenant_access(conn, tenant, level):
        raise HQError(403, "tenant_forbidden", tenant=tenant)


# ── registry & tenancy ─────────────────────────────────────────────────────────────────────────────────────────────────
def list_agents(conn: psycopg.Connection) -> list[dict]:
    return _all(conn, "SELECT agent_id, name_ar, name_en, role, trust_domain, readiness, autonomy_declared, autonomy_effective,"
                      " model_family, color FROM hq.agents ORDER BY agent_id")


def set_readiness(conn: psycopg.Connection, p: Principal, agent_id: str, readiness: str) -> dict:
    require_owner(p)
    row = _one(conn, "UPDATE hq.agents SET readiness = %s, updated_at = now() WHERE agent_id = %s RETURNING agent_id, readiness",
               (readiness, agent_id))
    if row is None:
        raise HQError(404, "unknown_agent")
    audit(conn, p, "agent.readiness", "ok", detail={"agent": agent_id, "readiness": readiness})
    return row


def create_tenant(conn: psycopg.Connection, p: Principal, tenant_id: str, display_name: str, sector: str | None) -> dict:
    require_owner(p)
    row = _one(conn, "INSERT INTO hq.tenants (tenant_id, display_name, sector) VALUES (%s, %s, %s)"
                     " ON CONFLICT (tenant_id) DO NOTHING RETURNING tenant_id, display_name, sector, status",
               (tenant_id, display_name, sector))
    if row is None:
        raise HQError(409, "tenant_exists")
    audit(conn, p, "tenant.create", "ok", tenant=tenant_id)
    return row


def set_tenant_access(conn: psycopg.Connection, p: Principal, agent_id: str, tenant_id: str, access: str | None) -> dict:
    require_owner(p)
    if access is None:
        conn.execute("DELETE FROM hq.agent_tenant_access WHERE agent_id = %s AND tenant_id = %s", (agent_id, tenant_id))
    else:
        conn.execute("INSERT INTO hq.agent_tenant_access (agent_id, tenant_id, access) VALUES (%s, %s, %s)"
                     " ON CONFLICT (agent_id, tenant_id) DO UPDATE SET access = EXCLUDED.access", (agent_id, tenant_id, access))
    audit(conn, p, "tenant.access", "ok", tenant=tenant_id, detail={"agent": agent_id, "access": access})
    return {"agent_id": agent_id, "tenant_id": tenant_id, "access": access}


def list_tenants(conn: psycopg.Connection) -> list[dict]:
    return _all(conn, "SELECT tenant_id, display_name, sector, status FROM hq.tenants"
                      " WHERE hq.agent_can_access(tenant_id, 'read') ORDER BY tenant_id")


# ── tasks ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
_TASK_COLS = ("tenant_id, task_id, project_id, title, assignee, created_by, parent_task_id, idempotency_key, state, effect_status,"
              " delegation_depth, due_at, created_at, updated_at")


def _event(conn: psycopg.Connection, p: Principal, tenant: str, task: UUID | str, kind: str, detail: dict | None = None,
           digest: str | None = None) -> None:
    conn.execute("INSERT INTO hq.task_events (tenant_id, task_id, actor, kind, payload_digest, detail) VALUES (%s, %s, %s, %s, %s, %s)",
                 (tenant, task, p.short_ref, kind, digest, Jsonb(detail or {})))


def create_task(conn: psycopg.Connection, p: Principal, *, tenant: str, title: str, idempotency_key: str,
                assignee: str | None = None, parent_task_id: UUID | None = None, project_id: UUID | None = None,
                due_at: datetime | None = None) -> dict:
    require_tenant(conn, tenant, "draft")
    if assignee is not None and conn.execute("SELECT 1 FROM hq.agents WHERE agent_id = %s", (assignee,)).fetchone() is None:
        raise HQError(422, "unknown_assignee", tenant=tenant)
    coordinator = p.is_owner or (p.gateway == "TD-A" and p.agent_id == "main")
    state = ("assigned" if assignee else "queued") if coordinator else "proposed"
    if parent_task_id is not None and _one(conn, "SELECT 1 AS x FROM hq.tasks WHERE tenant_id = %s AND task_id = %s"
                                               " AND hq.agent_can_access(tenant_id, 'read')", (tenant, parent_task_id)) is None:
        raise HQError(404, "parent_not_found", tenant=tenant)
    try:
        with conn.transaction():
            row = _one(conn, f"INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, parent_task_id, idempotency_key, state,"
                             f" project_id, due_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                             f" ON CONFLICT (tenant_id, idempotency_key) DO NOTHING RETURNING {_TASK_COLS}",
                       (tenant, title, assignee, p.short_ref, parent_task_id, idempotency_key, state, project_id, due_at))
    except psycopg.errors.CheckViolation as exc:
        if "delegation depth" in str(exc):
            raise HQError(422, "delegation_depth_exceeded", tenant=tenant) from None
        raise
    if row is None:  # same key in this tenant: return the existing task, never a second one
        existing = _one(conn, f"SELECT {_TASK_COLS} FROM hq.tasks WHERE tenant_id = %s AND idempotency_key = %s"
                              " AND hq.agent_can_access(tenant_id, 'read')", (tenant, idempotency_key))
        if existing is None:
            raise HQError(409, "idempotency_conflict", tenant=tenant)
        same = (existing["title"] == title and existing["assignee"] == assignee
                and existing["parent_task_id"] == (str(parent_task_id) if parent_task_id else None))
        if not same:
            raise HQError(409, "idempotency_key_reused_with_different_request", tenant=tenant)
        return {"created": False, "task": existing}
    _event(conn, p, tenant, row["task_id"], "created", {"state": state})
    audit(conn, p, "task.create", "ok", tenant=tenant, task=row["task_id"], detail={"state": state, "depth": row["delegation_depth"]})
    return {"created": True, "task": row}


def get_task(conn: psycopg.Connection, p: Principal, tenant: str, task_id: UUID) -> dict:
    row = _one(conn, f"SELECT {_TASK_COLS} FROM hq.tasks WHERE tenant_id = %s AND task_id = %s"
                     " AND hq.agent_can_access(tenant_id, 'read')", (tenant, task_id))
    if row is None:
        raise HQError(404, "task_not_found", tenant=tenant)
    return row


def list_tasks(conn: psycopg.Connection, p: Principal, *, tenant: str | None = None, assignee: str | None = None,
               state: str | None = None, title: str | None = None) -> list[dict]:
    return _all(conn, f"SELECT {_TASK_COLS} FROM hq.tasks WHERE hq.agent_can_access(tenant_id, 'read')"
                      " AND (%(t)s::text IS NULL OR tenant_id = %(t)s) AND (%(a)s::text IS NULL OR assignee = %(a)s)"
                      " AND (%(s)s::text IS NULL OR state = %(s)s) AND (%(ti)s::text IS NULL OR title = %(ti)s)"
                      " ORDER BY created_at, tenant_id, task_id LIMIT 200",
                {"t": tenant, "a": assignee, "s": state, "ti": title})


def transition_task(conn: psycopg.Connection, p: Principal, *, tenant: str, task_id: UUID, to_state: str,
                    assignee: str | None = None, note: str | None = None) -> dict:
    require_tenant(conn, tenant, "draft")
    task = _one(conn, f"SELECT {_TASK_COLS} FROM hq.tasks WHERE tenant_id = %s AND task_id = %s"
                      " AND hq.agent_can_access(tenant_id, 'read') FOR UPDATE", (tenant, task_id))
    if task is None:
        raise HQError(404, "task_not_found", tenant=tenant)
    coordinator = p.is_owner or (p.gateway == "TD-A" and p.agent_id == "main")
    if p.is_overseer:
        raise HQError(403, "oversight_has_no_execution_powers", tenant=tenant, task=task_id)
    if not coordinator:
        if task["assignee"] != p.agent_id:
            raise HQError(403, "not_assignee", tenant=tenant, task=task_id)
        if task["state"] == "proposed":
            raise HQError(403, "only_owner_or_main_accept_proposals", tenant=tenant, task=task_id)
    try:
        with conn.transaction():
            row = _one(conn, f"UPDATE hq.tasks SET state = %s, assignee = coalesce(%s, assignee) WHERE tenant_id = %s AND task_id = %s"
                             f" RETURNING {_TASK_COLS}", (to_state, assignee if coordinator else None, tenant, task_id))
    except psycopg.errors.CheckViolation as exc:
        code = "unreconciled_unknown_effect" if "unknown effect" in str(exc) else "illegal_transition"
        raise HQError(409, code, tenant=tenant, task=task_id, from_state=task["state"], to_state=to_state) from None
    _event(conn, p, tenant, task_id, "state", {"from": task["state"], "to": to_state, "note": (note or "")[:200]})
    audit(conn, p, "task.transition", "ok", tenant=tenant, task=task_id, detail={"from": task["state"], "to": to_state})
    return row


# ── grants ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
_GRANT_COLS = ("tenant_id, grant_id, grantor, grantee, task_ids, operations, caps, valid_from, valid_until, status,"
               " revoked_reason, revoked_at, (status = 'active' AND valid_until <= now()) AS expired")
_OP_MATCH = ("EXISTS (SELECT 1 FROM unnest(g.operations) o WHERE o = {op}"
             " OR (right(o, 1) = '*' AND left({op}, length(o) - 1) = left(o, length(o) - 1)))")


def issue_grant(conn: psycopg.Connection, p: Principal, *, tenant: str, grantee: str, operations: list[str],
                task_ids: list[UUID], caps: dict, ttl_seconds: int) -> dict:
    if p.is_owner:
        grantor = "owner"
    elif p.gateway == "TD-A" and p.agent_id == "main":
        grantor = "agent:main"
        if ttl_seconds > 24 * 3600:
            raise HQError(422, "main_grants_are_at_most_24h", tenant=tenant)
        td = conn.execute("SELECT trust_domain FROM hq.agents WHERE agent_id = %s", (grantee,)).fetchone()
        if grantee == "main" or td is None or td[0] != "TD-A":
            raise HQError(403, "main_grants_only_to_td_a_agents", tenant=tenant)
    else:
        raise HQError(403, "only_owner_or_main_grant", tenant=tenant)
    require_tenant(conn, tenant, "write" if not p.is_owner else "read")
    if conn.execute("SELECT EXISTS (SELECT 1 FROM hq.agents WHERE agent_id = %s)", (grantee,)).fetchone()[0] is not True:
        raise HQError(422, "unknown_grantee", tenant=tenant)
    # (the grantee's own tenant access is checked again at use time by hq.preflight: a grant never widens tenant access)
    for tid in task_ids:
        if _one(conn, "SELECT 1 AS x FROM hq.tasks WHERE tenant_id = %s AND task_id = %s", (tenant, tid)) is None:
            raise HQError(422, "grant_task_not_in_tenant", tenant=tenant)
    try:
        with conn.transaction():
            row = _one(conn, f"INSERT INTO hq.grants (tenant_id, grantor, grantee, task_ids, operations, caps, valid_until)"
                             f" VALUES (%s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s)) RETURNING {_GRANT_COLS}",
                       (tenant, grantor, grantee, list(task_ids), operations, Jsonb(caps), float(ttl_seconds)))
    except psycopg.errors.CheckViolation:
        raise HQError(422, "grant_rejected", tenant=tenant) from None
    audit(conn, p, "grant.issue", "ok", tenant=tenant, detail={"grant": row["grant_id"], "grantee": grantee, "ops": operations})
    return row


def revoke_grant(conn: psycopg.Connection, p: Principal, *, tenant: str, grant_id: UUID, reason: str) -> dict:
    if not (p.is_owner or (p.gateway == "TD-A" and p.agent_id == "main")):
        raise HQError(403, "only_owner_or_main_revoke", tenant=tenant)
    row = _one(conn, f"UPDATE hq.grants g SET status = 'revoked', revoked_reason = %s, revoked_by = %s, revoked_at = now()"
                     f" WHERE g.tenant_id = %s AND g.grant_id = %s AND g.status = 'active' RETURNING {_GRANT_COLS}",
               (reason, p.short_ref, tenant, grant_id))
    if row is None:
        raise HQError(404, "grant_not_active", tenant=tenant)
    audit(conn, p, "grant.revoke", "ok", tenant=tenant, detail={"grant": str(grant_id)})
    return row


def check_grant(conn: psycopg.Connection, p: Principal, *, agent_id: str, tenant: str, operation: str,
                task_id: UUID | None = None) -> dict:
    if not p.is_owner and p.agent_id != agent_id:
        raise HQError(403, "grant_check_of_another_agent", tenant=tenant)
    if not p.is_owner and not _tenant_access(conn, tenant, "read"):
        return {"active": False, "reason": "tenant_forbidden"}
    row = _one(conn, f"SELECT g.grant_id, g.valid_until FROM hq.grants g WHERE g.tenant_id = %(t)s AND g.grantee = %(a)s"
                     f" AND g.status = 'active' AND g.valid_from <= now() AND g.valid_until > now()"
                     f" AND {_OP_MATCH.format(op='%(op)s')}"
                     f" AND (cardinality(g.task_ids) = 0 OR %(task)s::uuid = ANY (g.task_ids))"
                     f" ORDER BY g.valid_until DESC LIMIT 1", {"t": tenant, "a": agent_id, "op": operation, "task": task_id})
    return {"active": row is not None, "grant_id": row["grant_id"] if row else None, "valid_until": row["valid_until"] if row else None}


# ── approvals ──────────────────────────────────────────────────────────────────────────────────────────────────────────
_APPROVAL_COLS = ("tenant_id, request_id, task_id, agent_id, action, payload_digest, summary, status, decided_by, decided_at,"
                  " created_at, expires_at, used_at")


def request_approval(conn: psycopg.Connection, p: Principal, *, tenant: str, task_id: UUID, action: str, payload_digest: str,
                     summary: dict, ttl_seconds: int = APPROVAL_TTL_DEFAULT) -> dict:
    require_executor(p)
    require_tenant(conn, tenant, "write")
    task = get_task(conn, p, tenant, task_id)
    if task["assignee"] != p.agent_id:
        raise HQError(403, "not_assignee", tenant=tenant, task=task_id)
    row = _one(conn, f"INSERT INTO hq.approvals (tenant_id, task_id, agent_id, action, payload_digest, summary, expires_at)"
                     f" VALUES (%s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))"
                     f" ON CONFLICT (tenant_id, agent_id, task_id, action, payload_digest) WHERE status = 'pending' DO NOTHING"
                     f" RETURNING {_APPROVAL_COLS}",
               (tenant, task_id, p.agent_id, action, payload_digest, Jsonb(summary), float(ttl_seconds)))
    created = row is not None
    if row is None:
        row = _one(conn, f"SELECT {_APPROVAL_COLS} FROM hq.approvals WHERE tenant_id = %s AND agent_id = %s AND task_id = %s"
                         " AND action = %s AND payload_digest = %s AND status = 'pending'",
                   (tenant, p.agent_id, task_id, action, payload_digest))
    if created:
        audit(conn, p, "approval.request", "pending", tenant=tenant, task=task_id, digest=payload_digest, risk="external-effect",
              detail={"request": row["request_id"], "action": action, "notify_owner": True})
    return {"created": created, "approval": row}


def decide_approval(conn: psycopg.Connection, p: Principal, *, tenant: str, request_id: UUID, decision: str) -> dict:
    require_owner(p)
    status = {"approve": "approved", "deny": "denied"}[decision]
    row = _one(conn, f"UPDATE hq.approvals SET status = %s, decided_by = %s, decided_at = now()"
                     f" WHERE tenant_id = %s AND request_id = %s AND status = 'pending' AND expires_at > now() RETURNING {_APPROVAL_COLS}",
               (status, p.ref, tenant, request_id))
    if row is None:
        cur = _one(conn, "SELECT status, expires_at <= now() AS expired FROM hq.approvals WHERE tenant_id = %s AND request_id = %s",
                   (tenant, request_id))
        if cur is None:
            raise HQError(404, "approval_not_found", tenant=tenant)
        raise HQError(409, "approval_expired" if cur["expired"] else "approval_not_pending", tenant=tenant)
    audit(conn, p, "approval.decide", status, tenant=tenant, task=row["task_id"], digest=row["payload_digest"],
          detail={"request": str(request_id)})
    return row


def verify_and_consume(conn: psycopg.Connection, p: Principal, *, tenant: str, request_id: UUID, task_id: UUID, action: str,
                       payload_digest: str) -> dict:
    """ONE conditional UPDATE: approved AND digest matches AND not expired AND unused AND an active grant covers (agent, tenant,
    action, task) -> used. Concurrent consumers serialise on the row; exactly one sees status 'approved'."""
    require_executor(p)
    require_tenant(conn, tenant, "write")
    row = _one(conn, f"UPDATE hq.approvals a SET status = 'used', used_at = now()"
                     f" WHERE a.tenant_id = %(t)s AND a.request_id = %(r)s AND a.agent_id = %(a)s AND a.task_id = %(task)s"
                     f" AND a.action = %(op)s AND a.status = 'approved' AND a.payload_digest = %(d)s AND a.expires_at > now()"
                     f" AND a.used_at IS NULL"
                     f" AND EXISTS (SELECT 1 FROM hq.grants g WHERE g.tenant_id = a.tenant_id AND g.grantee = a.agent_id"
                     f"   AND g.status = 'active' AND g.valid_from <= now() AND g.valid_until > now()"
                     f"   AND {_OP_MATCH.format(op='a.action')}"
                     f"   AND (cardinality(g.task_ids) = 0 OR a.task_id = ANY (g.task_ids)))"
                     f" RETURNING {_APPROVAL_COLS}",
               {"t": tenant, "r": request_id, "a": p.agent_id, "task": task_id, "op": action, "d": payload_digest})
    if row is not None:
        audit(conn, p, "approval.consume", "used", tenant=tenant, task=task_id, digest=payload_digest, risk="external-effect",
              detail={"request": str(request_id)})
        return row
    cur = _one(conn, "SELECT status, payload_digest, task_id, action, expires_at <= now() AS expired FROM hq.approvals"
                     " WHERE tenant_id = %s AND request_id = %s AND agent_id = %s", (tenant, request_id, p.agent_id))
    if cur is None:
        code = "approval_not_found"
    elif cur["status"] == "used":
        code = "approval_already_used"
    elif cur["expired"] or cur["status"] == "expired":
        code = "approval_expired"
    elif cur["status"] != "approved":
        code = "approval_not_approved"
    elif cur["payload_digest"] != payload_digest or cur["task_id"] != str(task_id) or cur["action"] != action:
        code = "approval_digest_mismatch"
    else:
        code = "grant_inactive"
    raise HQError(409, code, tenant=tenant, task=task_id)


# ── effects ledger ─────────────────────────────────────────────────────────────────────────────────────────────────────
_EFFECT_COLS = ("tenant_id, effect_id, idempotency_key, agent_id, task_id, step, payload_digest, approval_request_id, state,"
                " attempt, effect_ref, last_error, reconcile_result, reconciled_by, reconciled_at, lease_until, created_at, updated_at")


def preflight_reasons(conn: psycopg.Connection, agent_id: str, tenant: str | None, task_id: UUID | None) -> list[str]:
    return list(conn.execute("SELECT hq.preflight(%s, %s, %s)", (agent_id, tenant, task_id)).fetchone()[0])


def _set_task_effect_status(conn: psycopg.Connection, tenant: str, task_id: Any, status: str) -> None:
    conn.execute("UPDATE hq.tasks SET effect_status = %s WHERE tenant_id = %s AND task_id = %s", (status, tenant, task_id))


def reserve_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, task_id: UUID, step: str, payload_digest: str,
                   approval_request_id: UUID | None = None, action: str | None = None, lease_seconds: int = 600) -> dict:
    """Reserve BEFORE executing. `execute` is True for exactly one caller per idempotency key; every other caller (a retry after a
    crash, a duplicate delivery, a concurrent worker) gets the existing record and must not execute."""
    require_executor(p)
    require_tenant(conn, tenant, "write")
    key = effect_key(p.agent_id, task_id, step, payload_digest)
    existing = _one(conn, f"SELECT {_EFFECT_COLS} FROM hq.effects WHERE tenant_id = %s AND idempotency_key = %s", (tenant, key))
    if existing is not None:
        return {"execute": False, "effect": _expire_lease_if_due(conn, p, existing)}
    task = get_task(conn, p, tenant, task_id)
    if task["assignee"] != p.agent_id or task["state"] not in TDA_EXECUTING_STATES:
        raise HQError(409, "task_not_executable_by_agent", tenant=tenant, task=task_id)
    reasons = preflight_reasons(conn, p.agent_id, tenant, task_id)
    if reasons:
        raise HQError(423, "effect_paused", tenant=tenant, task=task_id, reasons=reasons)
    row = _one(conn, f"INSERT INTO hq.effects (tenant_id, idempotency_key, agent_id, task_id, step, payload_digest,"
                     f" approval_request_id, lease_until) VALUES (%s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))"
                     f" ON CONFLICT (tenant_id, idempotency_key) DO NOTHING RETURNING {_EFFECT_COLS}",
               (tenant, key, p.agent_id, task_id, step, payload_digest, approval_request_id, float(lease_seconds)))
    if row is None:  # lost a race: someone reserved it between our read and our insert (their row is committed now)
        return {"execute": False, "effect": _one(conn, f"SELECT {_EFFECT_COLS} FROM hq.effects WHERE tenant_id = %s"
                                                       " AND idempotency_key = %s", (tenant, key))}
    if approval_request_id is not None:  # consumed in the SAME transaction: an approval can never back two effects
        verify_and_consume(conn, p, tenant=tenant, request_id=approval_request_id, task_id=task_id,
                           action=action or step, payload_digest=payload_digest)
    _set_task_effect_status(conn, tenant, task_id, "pending")
    audit(conn, p, "effect.reserve", "pending", tenant=tenant, task=task_id, digest=payload_digest, effect=row["effect_id"],
          risk="external-effect", detail={"step": step, "key": key})
    return {"execute": True, "effect": row}


def _expire_lease_if_due(conn: psycopg.Connection, p: Principal, eff: dict) -> dict:
    if eff["state"] != "pending":
        return eff
    row = _one(conn, f"UPDATE hq.effects SET state = 'unknown', last_error = 'lease_expired' WHERE tenant_id = %s AND effect_id = %s"
                     f" AND state = 'pending' AND lease_until < now() RETURNING {_EFFECT_COLS}", (eff["tenant_id"], eff["effect_id"]))
    if row is None:
        return eff
    _set_task_effect_status(conn, row["tenant_id"], row["task_id"], "unknown")
    audit(conn, p, "effect.unknown", "lease_expired", tenant=row["tenant_id"], task=row["task_id"], effect=row["effect_id"])
    return row


def _effect_for_update(conn: psycopg.Connection, p: Principal, tenant: str, effect_id: UUID) -> dict:
    eff = _one(conn, f"SELECT {_EFFECT_COLS} FROM hq.effects WHERE tenant_id = %s AND effect_id = %s"
                     " AND hq.agent_can_access(tenant_id, 'read') AND (hq.is_owner() OR agent_id = hq.current_agent()) FOR UPDATE",
               (tenant, effect_id))
    if eff is None:
        raise HQError(404, "effect_not_found", tenant=tenant)
    return eff


def get_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID) -> dict:
    eff = _one(conn, f"SELECT {_EFFECT_COLS} FROM hq.effects WHERE tenant_id = %s AND effect_id = %s"
                     " AND hq.agent_can_access(tenant_id, 'read') AND (hq.is_owner() OR agent_id = hq.current_agent())",
               (tenant, effect_id))
    if eff is None:
        raise HQError(404, "effect_not_found", tenant=tenant)
    return eff


def _effect_update(conn: psycopg.Connection, p: Principal, tenant: str, eff: dict, sets: str, params: tuple, *, task_status: str,
                   action: str, outcome: str) -> dict:
    try:
        with conn.transaction():
            row = _one(conn, f"UPDATE hq.effects SET {sets} WHERE tenant_id = %s AND effect_id = %s RETURNING {_EFFECT_COLS}",
                       (*params, tenant, eff["effect_id"]))
    except psycopg.errors.CheckViolation:
        raise HQError(409, "illegal_effect_transition", tenant=tenant, task=eff["task_id"], state=eff["state"]) from None
    _set_task_effect_status(conn, tenant, row["task_id"], task_status)
    audit(conn, p, action, outcome, tenant=tenant, task=row["task_id"], effect=row["effect_id"], digest=row["payload_digest"])
    return row


def confirm_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, effect_ref: str) -> dict:
    require_executor(p)
    eff = _effect_for_update(conn, p, tenant, effect_id)
    if eff["state"] == "confirmed" and eff["effect_ref"] == effect_ref:
        return eff  # idempotent confirmation
    if eff["state"] != "pending":
        raise HQError(409, "effect_not_pending", tenant=tenant, task=eff["task_id"], state=eff["state"])
    return _effect_update(conn, p, tenant, eff, "state = 'confirmed', effect_ref = %s", (effect_ref,), task_status="confirmed",
                          action="effect.confirm", outcome="confirmed")


def mark_unknown(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, error: str) -> dict:
    require_executor(p)
    eff = _effect_for_update(conn, p, tenant, effect_id)
    if eff["state"] == "unknown":
        return eff
    if eff["state"] != "pending":
        raise HQError(409, "effect_not_pending", tenant=tenant, task=eff["task_id"], state=eff["state"])
    return _effect_update(conn, p, tenant, eff, "state = 'unknown', last_error = %s", (error[:200],), task_status="unknown",
                          action="effect.unknown", outcome="unknown")


def fail_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, error: str) -> dict:
    """Only for a DEFINITE failure (the provider said no / the request provably never left). Anything uncertain is mark_unknown."""
    require_executor(p)
    eff = _effect_for_update(conn, p, tenant, effect_id)
    if eff["state"] != "pending":
        raise HQError(409, "effect_not_pending", tenant=tenant, task=eff["task_id"], state=eff["state"])
    return _effect_update(conn, p, tenant, eff, "state = 'failed', last_error = %s", (error[:200],), task_status="failed",
                          action="effect.fail", outcome="failed")


def reconcile_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, result: str,
                     found_ref: str | None) -> dict:
    """The reconciler (owner principal in this prototype) looked at the external system: found -> confirmed with its ref;
    not_found -> not_found (which, and only which, re-opens the retry path)."""
    require_owner(p)
    eff = _effect_for_update(conn, p, tenant, effect_id)
    if eff["state"] != "unknown":
        raise HQError(409, "effect_not_unknown", tenant=tenant, task=eff["task_id"], state=eff["state"])
    if result == "found":
        if not found_ref:
            raise HQError(422, "found_ref_required", tenant=tenant)
        sets, params, status = ("state = 'confirmed', effect_ref = %s, reconcile_result = 'found', reconciled_by = %s,"
                                " reconciled_at = now()"), (found_ref, p.ref), "confirmed"
    else:
        sets, params, status = ("state = 'not_found', reconcile_result = 'not_found', reconciled_by = %s, reconciled_at = now()",
                                (p.ref,), "not_found")
    return _effect_update(conn, p, tenant, eff, sets, params, task_status=status, action="effect.reconcile", outcome=result)


def retry_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, lease_seconds: int = 600) -> dict:
    require_executor(p)
    eff = _effect_for_update(conn, p, tenant, effect_id)
    if eff["state"] == "unknown":
        raise HQError(409, "effect_unknown_requires_reconcile", tenant=tenant, task=eff["task_id"])
    if eff["state"] not in ("failed", "not_found"):
        raise HQError(409, "effect_not_retryable", tenant=tenant, task=eff["task_id"], state=eff["state"])
    if eff["attempt"] >= EFFECT_MAX_ATTEMPTS:
        raise HQError(409, "effect_max_attempts", tenant=tenant, task=eff["task_id"])
    reasons = preflight_reasons(conn, p.agent_id, tenant, UUID(eff["task_id"]))
    if reasons:
        raise HQError(423, "effect_paused", tenant=tenant, task=eff["task_id"], reasons=reasons)
    row = _effect_update(conn, p, tenant, eff,
                         "state = 'pending', attempt = attempt + 1, effect_ref = NULL, last_error = NULL,"
                         " lease_until = now() + make_interval(secs => %s)", (float(lease_seconds),),
                         task_status="pending", action="effect.retry", outcome="pending")
    return {"execute": True, "effect": row}


def sweep_effect_leases(conn: psycopg.Connection, p: Principal) -> int:
    require_owner(p)
    rows = _all(conn, "UPDATE hq.effects SET state = 'unknown', last_error = 'lease_expired' WHERE state = 'pending'"
                      " AND lease_until < now() RETURNING tenant_id, task_id, effect_id")
    for r in rows:
        _set_task_effect_status(conn, r["tenant_id"], r["task_id"], "unknown")
        audit(conn, p, "effect.unknown", "lease_expired", tenant=r["tenant_id"], task=r["task_id"], effect=r["effect_id"])
    return len(rows)


# ── budgets ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def set_budget(conn: psycopg.Connection, p: Principal, *, scope_kind: str, agent_id: str | None, period: str, cap_usd: Decimal) -> dict:
    require_owner(p)
    if (scope_kind == "global") != (agent_id is None):
        raise HQError(422, "global_budget_has_no_agent")
    row = _one(conn, "INSERT INTO hq.budgets (scope_kind, agent_id, period, cap_usd, updated_by) VALUES (%s, %s, %s, %s, %s)"
                     " ON CONFLICT ON CONSTRAINT budgets_scope_kind_agent_id_period_key"
                     " DO UPDATE SET cap_usd = EXCLUDED.cap_usd, updated_by = EXCLUDED.updated_by, updated_at = now()"
                     " RETURNING scope_kind, agent_id, period, cap_usd", (scope_kind, agent_id, period, cap_usd, p.short_ref))
    audit(conn, p, "budget.set", "ok", detail={"scope": scope_kind, "agent": agent_id, "period": period, "cap": str(cap_usd)})
    return row


def _budget_rows(conn: psycopg.Connection, agent_id: str, extra: Decimal = Decimal(0)) -> list[dict]:
    out = []
    for r in conn.execute("SELECT scope_kind, agent_id, period, cap_usd, spent_usd FROM hq.budget_status(%s)", (agent_id,)).fetchall():
        cap, spent = Decimal(r[3]), Decimal(r[4]) - extra
        pct = (spent / cap * 100) if cap > 0 else Decimal(100)
        out.append({"scope_kind": r[0], "agent_id": r[1], "period": r[2], "cap_usd": str(cap), "spent_usd": str(spent),
                    "percent": str(pct.quantize(Decimal("0.01"))),
                    "alerts": {str(t): pct >= t for t in ALERT_THRESHOLDS}})
    return out


def check_budget(conn: psycopg.Connection, p: Principal, agent_id: str) -> dict:
    """allow / deny for an agent: hard DENY when any applicable cap (global or this agent's, per day / month) is at >= 100%;
    alert flags at 50% and 80%. No cap configured = allow (the owner sets caps; the provider-side key limits stay the hard stop)."""
    if not p.is_owner and p.agent_id != agent_id:
        raise HQError(403, "budget_of_another_agent")
    budgets = _budget_rows(conn, agent_id)
    deny = any(b["alerts"]["100"] for b in budgets)
    level = max((t for b in budgets for t in ALERT_THRESHOLDS if b["alerts"][str(t)]), default=0)
    return {"agent_id": agent_id, "decision": "deny" if deny else "allow", "alert_level": level, "budgets": budgets}


def record_usage(conn: psycopg.Connection, p: Principal, *, tenant: str, agent_id: str, cost_usd: Decimal, tokens_in: int = 0,
                 tokens_out: int = 0, tokens_cached: int = 0, tokens_cache_write: int = 0, task_id: UUID | None = None) -> dict:
    if not p.is_owner and p.agent_id != agent_id:
        raise HQError(403, "usage_of_another_agent", tenant=tenant)
    require_tenant(conn, tenant, "read")
    try:
        with conn.transaction():
            conn.execute("INSERT INTO hq.usage_samples (tenant_id, agent_id, task_id, tokens_in, tokens_out, tokens_cached,"
                         " tokens_cache_write, cost_usd, recorded_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                         (tenant, agent_id, task_id, tokens_in, tokens_out, tokens_cached, tokens_cache_write, cost_usd, p.short_ref))
    except psycopg.errors.ForeignKeyViolation:
        raise HQError(422, "usage_task_not_in_tenant", tenant=tenant) from None
    before = {(b["scope_kind"], b["period"]): b for b in _budget_rows(conn, agent_id, extra=cost_usd)}
    status = check_budget(conn, p, agent_id)
    crossed = []
    for b in status["budgets"]:
        prev = before.get((b["scope_kind"], b["period"]))
        for t in ALERT_THRESHOLDS:
            if b["alerts"][str(t)] and not (prev and prev["alerts"][str(t)]):
                crossed.append({"scope_kind": b["scope_kind"], "period": b["period"], "threshold": t})
    for c in crossed:
        audit(conn, p, "budget.threshold", f"crossed_{c['threshold']}", tenant=tenant,
              detail={**c, "agent": agent_id, "notify_owner": c["threshold"] >= 80})
    return {**status, "crossed": crossed}


# ── kill switch & preflight ────────────────────────────────────────────────────────────────────────────────────────────
def set_kill_switch(conn: psycopg.Connection, p: Principal, *, scope: str, active: bool, reason: str | None) -> dict:
    require_owner(p)
    row = _one(conn, "INSERT INTO hq.kill_switch (scope, active, reason, set_by) VALUES (%s, %s, %s, %s)"
                     " ON CONFLICT (scope) DO UPDATE SET active = EXCLUDED.active, reason = EXCLUDED.reason,"
                     " set_by = EXCLUDED.set_by, at = now() RETURNING scope, active, reason, at", (scope, active, reason, p.short_ref))
    audit(conn, p, "kill_switch.set", "on" if active else "off", detail={"scope": scope})
    return row


def preflight(conn: psycopg.Connection, p: Principal, *, agent_id: str, tenant: str | None, task_id: UUID | None,
              operation: str | None) -> dict:
    """The single check the basht-hq plugin (before_tool_call) and the broker call before any effectful action. It returns only
    reason CODES (never an oversight finding or its evidence)."""
    if not p.is_owner and p.agent_id != agent_id:
        raise HQError(403, "preflight_of_another_agent")
    reasons = preflight_reasons(conn, agent_id, tenant, task_id)
    if operation and tenant and "tenant_forbidden" not in reasons:
        g = check_grant(conn, p, agent_id=agent_id, tenant=tenant, operation=operation, task_id=task_id)
        if not g["active"]:
            reasons.append("no_active_grant")
    return {"decision": "deny" if reasons else "allow", "reasons": reasons}


# ── oversight ──────────────────────────────────────────────────────────────────────────────────────────────────────────
_HOLD_COLS = ("hold_id, scope_kind, tenant_id, task_id, agent_id, source_agent, reason, evidence_refs, created_at, expires_at,"
              " alert_id, notify_owner, lifted_at, lifted_by, expiry_alerted_at,"
              " (lifted_at IS NULL AND expires_at > now()) AS active")


def place_hold(conn: psycopg.Connection, p: Principal, *, scope_kind: str, tenant: str | None, task_id: UUID | None,
               agent_id: str | None, reason: str, evidence_refs: list[str], ttl_seconds: int | None) -> dict:
    if not p.is_overseer:
        raise HQError(403, "oversight_endpoint_forbidden", tenant=tenant)
    ttl = HOLD_TTL_DEFAULT if ttl_seconds is None else ttl_seconds
    if not 60 <= ttl <= HOLD_TTL_MAX:
        raise HQError(422, "hold_ttl_out_of_range", tenant=tenant)
    if scope_kind == "agent" and (agent_id is None or agent_id.startswith("owner") or agent_id in OVERSIGHT_AGENTS):
        raise HQError(422, "hold_target_not_allowed", tenant=tenant)
    try:
        with conn.transaction():
            r = conn.execute("SELECT * FROM hq.place_hold(%s, %s, %s, %s, %s, %s, %s)",
                             (scope_kind, tenant, task_id, agent_id, reason, Jsonb(evidence_refs), ttl)).fetchone()
    except psycopg.Error as exc:
        state = getattr(exc, "sqlstate", None)
        if state == "HQ429":
            raise HQError(429, "hold_rate_limited", tenant=tenant) from None
        if state == "HQ422":
            raise HQError(422, "hold_target_invalid", tenant=tenant) from None
        if isinstance(exc, psycopg.errors.InsufficientPrivilege):
            raise HQError(403, "hold_forbidden", tenant=tenant) from None
        raise
    hold = _one(conn, f"SELECT {_HOLD_COLS} FROM hq.oversight_holds WHERE hold_id = %s", (r[0],))
    audit(conn, p, "oversight.hold", "placed", tenant=tenant, task=task_id,
          detail={"hold": str(r[0]), "alert": str(r[1]), "scope": scope_kind, "notify_owner": True})
    return {"hold": hold, "owner_notification": {"required": True, "alert_id": str(r[1]), "channel": "app_direct"}}


def list_holds(conn: psycopg.Connection, p: Principal, *, active_only: bool) -> list[dict]:
    require_oversight_reader(p)
    conn.execute("SELECT hq.sweep_expired_holds()")
    return _all(conn, f"SELECT {_HOLD_COLS} FROM hq.oversight_holds WHERE (hq.is_owner() OR hq.is_overseer())"
                      " AND (NOT %s OR (lifted_at IS NULL AND expires_at > now())) ORDER BY created_at DESC LIMIT 200", (active_only,))


def lift_hold(conn: psycopg.Connection, p: Principal, *, hold_id: UUID, reason: str | None) -> dict:
    if not p.is_owner:  # not main, not the holder, not the other overseer
        raise HQError(403, "only_owner_lifts_holds")
    ok = conn.execute("SELECT hq.lift_hold(%s, %s, %s)", (hold_id, p.ref, reason)).fetchone()[0]
    if not ok:
        raise HQError(409, "hold_not_active")
    audit(conn, p, "oversight.lift", "lifted", detail={"hold": str(hold_id)})
    return _one(conn, f"SELECT {_HOLD_COLS} FROM hq.oversight_holds WHERE hold_id = %s", (hold_id,))


def sweep_holds(conn: psycopg.Connection, p: Principal) -> int:
    require_oversight_reader(p)
    return conn.execute("SELECT hq.sweep_expired_holds()").fetchone()[0]


def raise_finding(conn: psycopg.Connection, p: Principal, *, severity: str, finding: str, evidence_refs: list[str],
                  tenant: str | None) -> dict:
    if not p.is_overseer:
        raise HQError(403, "oversight_endpoint_forbidden", tenant=tenant)
    try:
        with conn.transaction():
            alert_id = conn.execute("SELECT hq.raise_finding(%s, %s, %s, %s)",
                                    (severity, finding, Jsonb(evidence_refs), tenant)).fetchone()[0]
    except psycopg.errors.InsufficientPrivilege:
        raise HQError(403, "tenant_forbidden", tenant=tenant) from None
    audit(conn, p, "oversight.alert", "raised", tenant=tenant, detail={"alert": str(alert_id), "notify_owner": True})
    return {"alert_id": str(alert_id), "owner_notification": {"required": True, "channel": "app_direct"}}


def list_alerts(conn: psycopg.Connection, p: Principal, *, unacked_only: bool) -> list[dict]:
    require_oversight_reader(p)
    conn.execute("SELECT hq.sweep_expired_holds()")
    return _all(conn, "SELECT a.seq, a.alert_id, a.kind, a.source_agent, a.severity, a.finding, a.evidence_refs, a.tenant_id,"
                      " a.hold_id, a.notify_owner, a.at, k.acked_at FROM hq.oversight_alerts a"
                      " LEFT JOIN hq.oversight_alert_acks k ON k.alert_id = a.alert_id"
                      " WHERE (hq.is_owner() OR hq.is_overseer()) AND (NOT %s OR k.alert_id IS NULL) ORDER BY a.seq DESC LIMIT 200",
                (unacked_only,))


def ack_alert(conn: psycopg.Connection, p: Principal, *, alert_id: UUID) -> dict:
    require_owner(p)
    row = _one(conn, "INSERT INTO hq.oversight_alert_acks (alert_id, acked_by) VALUES (%s, %s) ON CONFLICT (alert_id) DO NOTHING"
                     " RETURNING alert_id, acked_at", (alert_id, p.ref))
    if row is None:
        raise HQError(409, "alert_already_acked_or_unknown")
    audit(conn, p, "oversight.ack", "ok", detail={"alert": str(alert_id)})
    return row


def verify_chains(conn: psycopg.Connection, p: Principal) -> dict:
    require_oversight_reader(p)
    a = _one(conn, "SELECT * FROM hq.audit_verify()")
    o = _one(conn, "SELECT * FROM hq.alerts_verify()")
    return {"audit_events": a, "oversight_alerts": o, "ok": bool(a["ok"] and o["ok"])}


def list_audit(conn: psycopg.Connection, p: Principal, *, limit: int) -> list[dict]:
    require_oversight_reader(p)
    return _all(conn, "SELECT seq, at, actor, gateway, agent_id, tenant_id, task_id, action, risk, params_digest, outcome, effect_id,"
                      " detail, encode(hash, 'hex') AS hash FROM hq.audit_events WHERE (hq.is_owner() OR hq.is_overseer())"
                      " ORDER BY seq DESC LIMIT %s", (limit,))


# ── knowledge ──────────────────────────────────────────────────────────────────────────────────────────────────────────
_KNOW_COLS = ("pk, record_id, scope_kind, tenant_id, domain, title, body, source, confidence, sensitivity, version, status,"
              " proposed_by, approved_by, created_at")


def propose_knowledge(conn: psycopg.Connection, p: Principal, *, scope_kind: str, tenant: str | None, domain: str, title: str,
                      body: str, source: str, confidence: str, sensitivity: str) -> dict:
    if (scope_kind == "global") != (tenant is None):
        raise HQError(422, "scope_kind_tenant_mismatch", tenant=tenant)
    if tenant is not None:
        require_tenant(conn, tenant, "draft")
    status, approved_by = ("approved", p.ref) if p.is_owner else ("proposed", None)
    row = _one(conn, f"INSERT INTO hq.knowledge_records (scope_kind, tenant_id, domain, title, body, source, confidence, sensitivity,"
                     f" status, proposed_by, approved_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_KNOW_COLS}",
               (scope_kind, tenant, domain, title, body, source, confidence, sensitivity, status, p.short_ref, approved_by))
    audit(conn, p, "knowledge.propose", status, tenant=tenant, detail={"record": row["record_id"], "scope": scope_kind})
    return row


def approve_knowledge(conn: psycopg.Connection, p: Principal, *, pk: int) -> dict:
    require_owner(p)
    row = _one(conn, f"UPDATE hq.knowledge_records SET status = 'approved', approved_by = %s WHERE pk = %s AND status = 'proposed'"
                     f" RETURNING {_KNOW_COLS}", (p.ref, pk))
    if row is None:
        raise HQError(404, "proposal_not_found")
    audit(conn, p, "knowledge.approve", "approved", tenant=row["tenant_id"], detail={"record": row["record_id"]})
    return row


def search_knowledge(conn: psycopg.Connection, p: Principal, *, query: str, tenant: str | None, domain: str | None) -> list[dict]:
    if tenant is not None:
        require_tenant(conn, tenant, "read")
    like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return _all(conn, f"SELECT {_KNOW_COLS} FROM hq.knowledge_records k"
                      " WHERE k.status = 'approved'"
                      "   AND (k.scope_kind = 'global' OR (k.scope_kind = 'tenant' AND hq.agent_can_access(k.tenant_id, 'read')))"
                      "   AND (%(t)s::text IS NULL OR k.scope_kind = 'global' OR k.tenant_id = %(t)s)"
                      "   AND (%(d)s::text IS NULL OR k.domain = %(d)s)"
                      "   AND (k.title ILIKE %(q)s OR k.body ILIKE %(q)s)"
                      " ORDER BY k.scope_kind DESC, k.created_at DESC LIMIT 50", {"t": tenant, "d": domain, "q": like})
