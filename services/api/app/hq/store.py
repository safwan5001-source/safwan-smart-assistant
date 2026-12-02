"""HQ control-plane operations. Every function runs inside `hq_transaction(conn, principal)` (app/hq/db.py).

Two layers of tenant isolation on every read: an explicit `hq.agent_can_access(tenant_id, ...)` predicate in the SQL text here,
and the row-level security policies of migrations_hq/0001 underneath (a query that forgot the predicate still sees nothing of
another tenant). Authority rules are checked here first (clear 403s) and again by the database (policies, triggers, SECURITY
DEFINER functions reading the verified principal).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import business as biz
from .auth import OVERSIGHT_AGENTS, Principal

HOLD_TTL_DEFAULT = 4 * 3600
HOLD_TTL_MAX = 24 * 3600
APPROVAL_TTL_DEFAULT = 15 * 60
APPROVAL_TTL_MAX = 24 * 3600
EFFECT_MAX_ATTEMPTS = 3
TDA_EXECUTING_STATES = ("assigned", "in_progress", "awaiting_approval", "effect_pending")
UNRESOLVED_EFFECT_STATES = ("pending", "in_flight", "unknown")
OVERSIGHT_TASK_KINDS = ("evidence_request", "remediation_request")
AUDIT_TASK_KIND = "audit_request"          # Phase 4: BASHT assigns, the overseer judges (migrations_hq/0011)
CHAINS = ("audit_events", "oversight_alerts", "gateway_tool_events")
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
        (p.short_ref, p.audit_gateway, p.agent_id, tenant, task, action, risk, digest, outcome[:60], effect, Jsonb(detail or {})),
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


def require_broker(p: Principal) -> None:
    """Effect OUTCOMES (in_flight, confirm, fail, retry) are recorded only by the BROKER principal, the executor (R4 H4 / P3).
    An agent (gateway principal) may reserve and may mark an effect unknown (the conservative direction), nothing more."""
    if not p.is_broker:
        raise HQError(403, "effect_outcome_broker_only")


def require_oversight_reader(p: Principal) -> None:
    if not (p.is_owner or p.is_overseer):
        raise HQError(403, "oversight_endpoint_forbidden")


def _tenant_access(conn: psycopg.Connection, tenant: str, level: str) -> bool:
    return bool(conn.execute("SELECT hq.agent_can_access(%s, %s)", (tenant, level)).fetchone()[0])


def require_tenant(conn: psycopg.Connection, tenant: str, level: str = "read") -> None:
    # Same refusal whether the tenant exists or not: no existence oracle across tenants.
    if not _tenant_access(conn, tenant, level):
        raise HQError(403, "tenant_forbidden", tenant=tenant)


# ── session-bound scope (R4 H3 / M3 / H2) ─────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Scope:
    tenant: str | None
    task_id: str | None
    binding_id: str | None = None

    @property
    def task_uuid(self) -> UUID | None:
        return UUID(self.task_id) if self.task_id else None


def resolve_scope(conn: psycopg.Connection, p: Principal, *, session_key: str | None, tenant: str | None,
                  task_id: UUID | str | None, need_tenant: bool = True, need_task: bool = False) -> Scope:
    """Where a call may read or act. Owner: what it names (unchanged). Gateway agents and the broker: the agent's LIVE session
    binding decides tenant and task server-side; a named tenant / task must equal it. Only `main` may act without a binding,
    and then it must name the tenant explicitly (never a merged multi-tenant read; tenant holds are evaluated for it)."""
    task = str(task_id).lower() if task_id is not None else None
    if p.is_owner:
        if session_key is not None:
            raise HQError(422, "session_key_not_for_owner", tenant=tenant)
        if need_tenant and tenant is None:
            raise HQError(422, "tenant_required")
        if need_task and task is None:
            raise HQError(422, "task_required", tenant=tenant)
        return Scope(tenant, task)
    if session_key is None:
        if p.agent_id != "main":
            raise HQError(403, "session_binding_required", tenant=tenant)
        if need_tenant and tenant is None:
            raise HQError(422, "tenant_required")
        if need_task and task is None:
            raise HQError(422, "task_required", tenant=tenant)
        return Scope(tenant, task)
    row = _one(conn, _LIVE_BINDING + " AND b.session_key = hq.logical_hook_key(%(a)s, %(k)s)", {"a": p.agent_id, "k": session_key})
    # a refusal is attributed to the BOUND tenant (or none), never to a tenant the caller typed: otherwise an agent could write
    # `refused.*` rows into another tenant's audit trail at will
    if row is None:
        raise HQError(404, "session_not_bound")
    if tenant is not None and tenant != row["tenant_id"]:
        raise HQError(409, "tenant_not_bound", tenant=row["tenant_id"])
    if task is not None and task != row["task_id"]:
        raise HQError(409, "task_not_bound", tenant=row["tenant_id"])
    return Scope(row["tenant_id"], row["task_id"], row["binding_id"])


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
_TASK_COLS = ("tenant_id, task_id, project_id, title, kind, assignee, created_by, parent_task_id, idempotency_key, state,"
              " owner_gate, origin_tenant_id, origin_task_id, origin,"
              " effect_status, delegation_depth, due_at, created_at, updated_at")


def _event(conn: psycopg.Connection, p: Principal, tenant: str, task: UUID | str, kind: str, detail: dict | None = None,
           digest: str | None = None) -> None:
    conn.execute("INSERT INTO hq.task_events (tenant_id, task_id, actor, kind, payload_digest, detail) VALUES (%s, %s, %s, %s, %s, %s)",
                 (tenant, task, p.short_ref, kind, digest, Jsonb(detail or {})))


def create_task(conn: psycopg.Connection, p: Principal, *, tenant: str, title: str, idempotency_key: str,
                assignee: str | None = None, parent_task_id: UUID | None = None, project_id: UUID | None = None,
                due_at: datetime | None = None, kind: str = "work", cross_tenant_origin: tuple[str, UUID] | None = None,
                texts: dict[str, str] | None = None, via: str = "tasks") -> dict:
    """`cross_tenant_origin` = (tenant, task) of the context a delegation comes FROM when it belongs to ANOTHER tenant (migrations_hq/0016):
    the task is then always created `proposed` with owner_gate = 'cross_tenant' and only the owner can accept it.
    `texts` = the free text of the request (title, and the brief of a delegation): scanned by the CP's DLP for every task main creates
    (round 5, owner decision 1, after the round-5 review)."""
    if p.is_broker or p.is_dispatcher:
        raise HQError(403, "broker_route_forbidden" if p.is_broker else "dispatcher_route_forbidden", tenant=tenant)
    if p.is_overseer:
        # R4 L5: oversight proposes evidence / remediation requests (always `proposed`, accepted only by the OWNER, R5 L5),
        # never work for TD-A agents; reading the tenant is enough to ask for evidence about it
        if kind not in OVERSIGHT_TASK_KINDS:
            raise HQError(403, "oversight_task_kind_forbidden", tenant=tenant)
        require_tenant(conn, tenant, "read")
    else:
        main = p.is_gateway_agent and p.gateway == "TD-A" and p.agent_id == "main"
        if kind == AUDIT_TASK_KIND and (p.is_owner or main):
            if assignee not in ("miyar", "haseen"):
                raise HQError(422, "audit_request_goes_to_oversight", tenant=tenant)
        elif kind != "work" and not p.is_owner:
            # R5 L5: the request kinds mark oversight-originated (owner-decided) tasks; TD-A agents create work only
            raise HQError(403, "task_kind_forbidden", tenant=tenant)
        require_tenant(conn, tenant, "draft")
    if assignee is not None and conn.execute("SELECT 1 FROM hq.agents WHERE agent_id = %s", (assignee,)).fetchone() is None:
        raise HQError(422, "unknown_assignee", tenant=tenant)
    coordinator = p.is_owner or (p.gateway == "TD-A" and p.agent_id == "main")
    state = ("assigned" if assignee else "queued") if coordinator and cross_tenant_origin is None else "proposed"
    parent = None
    if parent_task_id is not None:
        parent = _one(conn, "SELECT state, created_by, origin FROM hq.tasks WHERE tenant_id = %s AND task_id = %s"
                            " AND hq.agent_can_access(tenant_id, 'read')", (tenant, parent_task_id))
        if parent is None:
            raise HQError(404, "parent_not_found", tenant=tenant)
    # (round 5 review) the parent (or the context of a cross-tenant proposal) must not be `proposed` (an unaccepted proposal is no anchor
    # for anybody), and for main's `work` not finished either (done / failed / cancelled); the owner's follow-ups and the overseers'
    # requests under a finished task stay allowed. The database is authoritative (migrations_hq/0018: same rule, parent locked FOR SHARE);
    # this early check only gives the clean code. An exact replay is answered below, never refused here.
    is_main = not p.is_owner and p.is_gateway_agent and p.gateway == "TD-A" and p.agent_id == "main"
    dead = DEAD_PARENT_STATES if is_main and kind == "work" else ("proposed",)
    context_states = [parent["state"]] if parent else []
    if cross_tenant_origin is not None:
        ctx = _one(conn, "SELECT state FROM hq.tasks WHERE tenant_id = %s AND task_id = %s AND hq.agent_can_access(tenant_id, 'read')",
                   cross_tenant_origin)
        context_states.append(ctx["state"] if ctx else None)
    if any(st in dead for st in context_states) and _one(
            conn, "SELECT 1 AS x FROM hq.tasks WHERE tenant_id = %s AND idempotency_key = %s", (tenant, idempotency_key)) is None:
        raise HQError(409, "parent_not_live", tenant=tenant)
    rooted = False
    if not p.is_owner and p.gateway == "TD-A" and p.agent_id == "main":
        rooted = main_creation_gate(conn, p, tenant=tenant, idempotency_key=idempotency_key, parent=parent,
                                    gated=cross_tenant_origin is not None, texts=texts or {"title": title},
                                    parent_task_id=parent_task_id)
    try:
        with conn.transaction():
            conn.execute("SELECT set_config('hq.create_via', %s, true)", (via,))   # informational, for the database's digest event
            row = _one(conn, f"INSERT INTO hq.tasks (tenant_id, title, assignee, created_by, parent_task_id, idempotency_key, state,"
                             f" project_id, due_at, kind, owner_gate, origin_tenant_id, origin_task_id)"
                             f" VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                             f" ON CONFLICT (tenant_id, idempotency_key) DO NOTHING RETURNING {_TASK_COLS}",
                       (tenant, title, assignee, p.short_ref, parent_task_id, idempotency_key, state, project_id, due_at, kind,
                        "cross_tenant" if cross_tenant_origin else None, cross_tenant_origin[0] if cross_tenant_origin else None,
                        cross_tenant_origin[1] if cross_tenant_origin else None))
    except psycopg.errors.CheckViolation as exc:
        if "delegation depth" in str(exc):
            raise HQError(422, "delegation_depth_exceeded", tenant=tenant) from None
        raise
    except psycopg.Error as exc:
        mapped = _main_creation_sql_error(exc, tenant)       # the database's own copy of the gate (migrations_hq/0018 trigger)
        if mapped is None:
            raise
        raise mapped from None
    if row is None:  # same key in this tenant: return the existing task, never a second one
        existing = _one(conn, f"SELECT {_TASK_COLS} FROM hq.tasks WHERE tenant_id = %s AND idempotency_key = %s"
                              " AND hq.agent_can_access(tenant_id, 'read')", (tenant, idempotency_key))
        if existing is None:
            raise HQError(409, "idempotency_conflict", tenant=tenant)
        same = (existing["title"] == title and existing["assignee"] == assignee and existing["kind"] == kind
                and existing["parent_task_id"] == (str(parent_task_id) if parent_task_id else None))
        if not same:
            raise HQError(409, "idempotency_key_reused_with_different_request", tenant=tenant)
        return {"created": False, "task": existing}
    _event(conn, p, tenant, row["task_id"], "created", {"state": state})
    audit(conn, p, "task.create", "ok", tenant=tenant, task=row["task_id"],
          detail={"state": state, "depth": row["delegation_depth"], "kind": kind,
                  **({"origin": row["origin"]} if row["origin"] else {}),
                  **({"cross_tenant_origin": {"tenant": cross_tenant_origin[0], "task": str(cross_tenant_origin[1])}} if cross_tenant_origin else {})})
    # (round 5, owner decision 1) every main-rooted task is flagged for the owner with ONE `task.main_top_level` audit event
    # (`notify_owner`, counts against the caps): written by the database's AFTER INSERT trigger (migrations_hq/0018
    # hq.tasks_main_creation_digest), so raw SQL produces it too and the API never logs it twice
    return {"created": True, "task": row}


DEAD_PARENT_STATES = ("proposed", "done", "failed", "cancelled")
MAIN_TASK_LIMIT = "main_task_creations_per_hour"     # migrations_hq/0017 (renamed from 0016's delegations_without_parent_...)
MAIN_TASK_LIMIT_DEFAULT = 20


def main_creation_gate(conn: psycopg.Connection, p: Principal, *, tenant: str, idempotency_key: str, parent: dict | None = None,
                       gated: bool = False, texts: dict[str, str] | None = None, parent_task_id: UUID | None = None) -> bool:
    """(C, round 4) ONE hourly counter for every task `main` creates: POST /tasks and POST /tasks/delegate, any tenant, with or without
    a parent. An exact replay of an existing key is NOT counted and never refused here: the idempotency path answers it with the existing
    task. Serialised by an advisory lock, so parallel calls cannot all pass.

    (Round 5, owner decision 1, after the round-5 review) main MAY create top-level tasks, but the hourly counter is not the only brake.
    For EVERY task main creates: the global counter (429 delegation_rate_limited), no kill switch / oversight hold on main, the tenant or the
    parent task (423 held) and the CP's DLP scan of the free text (422 content_refused / hidden_characters_refused). A task is MAIN-ROOTED
    unless it is an owner-gated cross-tenant proposal or its parent is a live task the OWNER created outside a main-rooted tree; for a
    main-rooted creation also WRITE access to the tenant (403 top_level_needs_write_access), fewer than `open_max` open main-rooted tasks of
    main in the tenant (409 open_top_level_cap) and fewer than `per_hour` created in the last hour, whatever their state now (429
    top_level_rate_limited); caps from hq.top_level_caps (0 = revoked). The database enforces all of it except DLP (migrations_hq/0018
    trigger hq.tasks_main_creation_guard, with the same hold scope: hq.main_creation_held). Returns whether the task is main-rooted."""
    conn.execute("SELECT pg_advisory_xact_lock(726202423)")
    if _one(conn, "SELECT 1 AS x FROM hq.tasks WHERE tenant_id = %s AND idempotency_key = %s", (tenant, idempotency_key)) is not None:
        return False
    limit = (_one(conn, "SELECT value FROM hq.limits WHERE name = %s", (MAIN_TASK_LIMIT,)) or {"value": MAIN_TASK_LIMIT_DEFAULT})["value"]
    used = _one(conn, "SELECT count(*) AS n FROM hq.tasks WHERE created_by = 'agent:main' AND created_at > clock_timestamp() - interval '1 hour'")["n"]
    if used >= limit:
        raise HQError(429, "delegation_rate_limited", tenant=tenant)
    stops = sorted(x for x in preflight_reasons(conn, p.agent_id, tenant, parent_task_id) if x.startswith(("oversight_hold", "kill_switch")))
    if stops:
        raise HQError(423, "held", tenant=tenant, reasons=stops)
    rooted = not gated and (parent is None or not (parent["created_by"] == "owner" and parent["origin"] is None
                                                   and parent["state"] not in DEAD_PARENT_STATES))
    if rooted:
        if not _tenant_access(conn, tenant, "write"):
            raise HQError(403, "top_level_needs_write_access", tenant=tenant)
        caps = _one(conn, "SELECT open_max, per_hour FROM hq.top_level_caps_of(%s)", (tenant,))
        n = _main_rooted_counts(conn, tenant)
        if n["open"] >= caps["open_max"]:
            raise HQError(409, "open_top_level_cap", tenant=tenant, open_max=caps["open_max"])
        if n["hour"] >= caps["per_hour"]:
            raise HQError(429, "top_level_rate_limited", tenant=tenant, per_hour=caps["per_hour"])
    from .cp_tools import dlp_check
    dlp_check(conn, p, tenant, {k: v for k, v in (texts or {}).items() if v}, route="task_top_level" if rooted else "task_main")
    return rooted


def _main_rooted_counts(conn: psycopg.Connection, tenant: str) -> dict:
    return _one(conn, "SELECT count(*) FILTER (WHERE state NOT IN ('done', 'failed', 'cancelled')) AS open,"
                      " count(*) FILTER (WHERE created_at > clock_timestamp() - interval '1 hour') AS hour"
                      " FROM hq.tasks WHERE tenant_id = %s AND created_by = 'agent:main' AND origin IS NOT NULL", (tenant,))


def _main_creation_sql_error(exc: psycopg.Error, tenant: str) -> HQError | None:
    """The trigger's refusals (they fire only when the API's checks were bypassed or raced) -> the API's codes."""
    state, text = getattr(exc, "sqlstate", None), str(exc)
    if state == "HQ429":
        return HQError(429, "top_level_rate_limited" if "top-level" in text else "delegation_rate_limited", tenant=tenant)
    if state == "HQ409" and "open top-level cap" in text:
        return HQError(409, "open_top_level_cap", tenant=tenant)
    if state == "HQ409" and "parent task not live" in text:
        return HQError(409, "parent_not_live", tenant=tenant)
    if state == "HQ423":
        return HQError(423, "held", tenant=tenant)
    if isinstance(exc, psycopg.errors.InsufficientPrivilege) and "write access" in text:
        return HQError(403, "top_level_needs_write_access", tenant=tenant)
    return None


TOP_LEVEL_SCOPE_RE = re.compile(r"^(\*|[a-z][a-z0-9-]{1,47})$")


def set_top_level_caps(conn: psycopg.Connection, p: Principal, *, scope: str, open_max: int, per_hour: int) -> dict:
    """OWNER only: the caps on main's top-level (main-rooted) tasks for one tenant or '*' (every tenant without a row). 0 / 0 revokes."""
    require_owner(p)
    if not TOP_LEVEL_SCOPE_RE.fullmatch(scope) or not (0 <= open_max <= 1000 and 0 <= per_hour <= 1000):
        raise HQError(422, "top_level_caps_invalid")
    conn.execute("SELECT hq.set_top_level_caps(%s, %s, %s)", (scope, open_max, per_hour))
    audit(conn, p, "task.top_level_caps", "set", tenant=None if scope == "*" else scope,
          detail={"scope": scope, "open_max": open_max, "per_hour": per_hour, "revoked": open_max == 0 or per_hour == 0})
    return {"scope": scope, "open_max": open_max, "per_hour": per_hour}


def list_top_level_caps(conn: psycopg.Connection, p: Principal) -> dict:
    """OWNER only: the configured caps and, per tenant, main's open / last-hour main-rooted tasks against the caps that apply."""
    require_owner(p)
    caps = _all(conn, "SELECT scope, open_max, per_hour, updated_by, updated_at FROM hq.top_level_caps ORDER BY scope")
    usage = _all(conn, "SELECT x.tenant_id, x.open, x.hour AS last_hour, c.open_max, c.per_hour FROM ("
                       " SELECT tenant_id, count(*) FILTER (WHERE state NOT IN ('done', 'failed', 'cancelled')) AS open,"
                       "        count(*) FILTER (WHERE created_at > clock_timestamp() - interval '1 hour') AS hour"
                       " FROM hq.tasks WHERE created_by = 'agent:main' AND origin IS NOT NULL GROUP BY tenant_id) x"
                       " CROSS JOIN LATERAL hq.top_level_caps_of(x.tenant_id) c ORDER BY x.tenant_id")
    return {"caps": caps, "usage": usage}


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
    if p.is_broker or p.is_dispatcher:
        raise HQError(403, "broker_route_forbidden" if p.is_broker else "dispatcher_route_forbidden", tenant=tenant)
    require_tenant(conn, tenant, "read" if p.is_overseer else "draft")   # an overseer only ever reaches its own audit task below
    task = _one(conn, f"SELECT {_TASK_COLS} FROM hq.tasks WHERE tenant_id = %s AND task_id = %s"
                      " AND hq.agent_can_access(tenant_id, 'read') FOR UPDATE", (tenant, task_id))
    if task is None:
        raise HQError(404, "task_not_found", tenant=tenant)
    coordinator = p.is_owner or (p.gateway == "TD-A" and p.agent_id == "main")
    if task["owner_gate"] and task["state"] == "proposed" and not p.is_owner:
        # migrations_hq/0016: a cross-tenant delegation leaves `proposed` only by an OWNER decision (the database trigger says the same)
        raise HQError(403, "cross_tenant_task_needs_owner_acceptance", tenant=tenant, task=task_id)
    if task["kind"] == AUDIT_TASK_KIND and not p.is_owner:
        # Phase 4: BASHT assigned it, but only the assigned overseer moves it (independence of the judgment); main cannot cancel,
        # close, block or reassign it. migrations_hq/0011 tasks_audit_independence_guard enforces the same in the database.
        if task["assignee"] != p.agent_id or not p.is_overseer:
            raise HQError(403, "audit_request_assignee_only", tenant=tenant, task=task_id)
        if assignee is not None and assignee != task["assignee"]:
            raise HQError(403, "audit_request_assignment_owner_only", tenant=tenant, task=task_id)
        coordinator = False
    elif p.is_overseer:
        raise HQError(403, "oversight_has_no_execution_powers", tenant=tenant, task=task_id)
    if task["kind"] in OVERSIGHT_TASK_KINDS and not p.is_owner:
        # R5 L5: an overseer's evidence / remediation request leaves `proposed` only by an OWNER decision, and only the owner
        # (re)assigns it; main has no coordinator powers over it. Once the owner assigned it, only its assignee moves it on.
        # migrations_hq/0004 enforces the same in the database (tasks_oversight_guard).
        if task["state"] == "proposed":
            raise HQError(403, "oversight_request_needs_owner_decision", tenant=tenant, task=task_id)
        if assignee is not None and assignee != task["assignee"]:
            raise HQError(403, "oversight_request_assignment_owner_only", tenant=tenant, task=task_id)
        if task["assignee"] != p.agent_id:
            raise HQError(403, "not_assignee", tenant=tenant, task=task_id)
        coordinator = False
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
    except psycopg.Error as exc:
        # migrations_hq/0017 grants_caps_gate (owner decision D): an operation that overlaps a vocabulary row whose caps nothing enforces
        # is not grantable at all, by the owner or by main (operations outside the vocabulary are unaffected)
        if getattr(exc, "sqlstate", None) == "HQ422" and "caps not enforced" in str(exc):
            raise HQError(422, "operation_caps_not_enforced", tenant=tenant) from None
        raise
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
    # (D, round 4) an operation of the grant vocabulary is usable only while its caps are enforced (hq.operation_enabled): a grant
    # issued before the gate, or an operation switched off again, is dead here (preflight denies: operation_caps_not_enforced)
    if conn.execute("SELECT hq.operation_grantable(%s) AND NOT hq.operation_enabled(%s)", (operation, operation)).fetchone()[0]:
        return {"active": False, "grant_id": None, "valid_until": None, "reason": "operation_caps_not_enforced"}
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
_EFFECT_COLS = ("tenant_id, effect_id, idempotency_key, agent_id, task_id, step, action_class, payload_digest, approval_request_id,"
                " state, attempt, effect_ref, last_error, reconcile_result, reconciled_by, reconciled_at, lease_until, created_at,"
                " updated_at")
_CLASS_SUFFIX = re.compile(r"(?:[_.:-][0-9]+)+$")
_EFFECT_CLASS_LOCK = 72_620_241  # advisory-lock namespace (two-int form) of reserve_effect; the migration runners use the bigint form


def action_class_of(step: str, action: str | None) -> str:
    """The effect's action class: the `action` the broker derives from its ROUTE (never model text); without one, the step with
    any trailing numeric suffix removed, so `create_invoice_2` is the same class as `create_invoice` (R4 P2)."""
    if action:
        return action
    return _CLASS_SUFFIX.sub("", step) or step


def _is_class_conflict(exc: psycopg.Error) -> bool:
    return isinstance(exc, psycopg.errors.UniqueViolation) and \
        getattr(getattr(exc, "diag", None), "constraint_name", None) == "effects_one_unresolved_per_class"


def preflight_reasons(conn: psycopg.Connection, agent_id: str, tenant: str | None, task_id: UUID | None) -> list[str]:
    return list(conn.execute("SELECT hq.preflight(%s, %s, %s)", (agent_id, tenant, task_id)).fetchone()[0])


def _set_task_effect_status(conn: psycopg.Connection, tenant: str, task_id: Any, status: str) -> None:
    conn.execute("UPDATE hq.tasks SET effect_status = %s WHERE tenant_id = %s AND task_id = %s", (status, tenant, task_id))


def reserve_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, task_id: UUID, step: str, payload_digest: str,
                   approval_request_id: UUID | None = None, action: str | None = None, lease_seconds: int = 600,
                   business: dict | None = None) -> dict:
    """Reserve BEFORE executing. `execute` is True for exactly one caller per idempotency key; every other caller (a retry after a
    crash, a duplicate delivery, a concurrent worker) gets the existing record and must not execute. The SEND permission is the
    broker's pending -> in_flight transition (mark_in_flight), which exactly one caller wins.

    R4 H4: while any effect of the same (tenant, task, action class) is pending / in_flight / unknown, a reservation with a
    different payload or step is refused (409 effect_unresolved); the database enforces the same with a partial unique index.

    R5 N1: every reservation of one (tenant, task, class) first takes a transaction-scoped advisory lock, so concurrent identical
    reservations are serialised: the second one runs its idempotency-key lookup only after the first has committed (READ
    COMMITTED: a fresh snapshot per statement) and gets the replay, never 409 effect_unresolved. The key is re-checked on every
    later path too (class pre-check, class-index conflict), belt and braces.
    R5 N2: the BROKER must name the route-derived `action` (422 action_required); its class never falls back to the step.
    P2 Track C (item 6): with `business`, the control plane computes the operation's business fingerprint and refuses (409
    duplicate_business_operation) a reservation that repeats a live operation of the same tenant in ANY task / by ANY agent
    (app/hq/business.py), unless a single-use owner override for exactly this request exists."""
    require_executor(p)
    if p.is_broker and not action:
        raise HQError(422, "action_required", tenant=tenant, task=task_id)
    fp = None
    if business is not None:
        try:
            fp = biz.compute(business)
        except biz.FingerprintInvalid as e:
            raise HQError(422, "business_fingerprint_invalid", tenant=tenant, task=task_id, reason=e.reason) from None
    require_tenant(conn, tenant, "write")
    cls = action_class_of(step, action)
    key = effect_key(p.agent_id, task_id, step, payload_digest)
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (_EFFECT_CLASS_LOCK, f"{tenant}|{UUID(str(task_id))}|{cls}"))

    def replay() -> dict | None:
        found = _one(conn, f"SELECT {_EFFECT_COLS} FROM hq.effects WHERE tenant_id = %s AND idempotency_key = %s", (tenant, key))
        return None if found is None else {"execute": False, "effect": _expire_lease_if_due(conn, p, found)}

    existing = replay()
    if existing is not None:
        return existing
    task = get_task(conn, p, tenant, task_id)
    if task["assignee"] != p.agent_id or task["state"] not in TDA_EXECUTING_STATES:
        raise HQError(409, "task_not_executable_by_agent", tenant=tenant, task=task_id)
    blocking = _one(conn, f"SELECT {_EFFECT_COLS} FROM hq.effects WHERE tenant_id = %s AND task_id = %s AND action_class = %s"
                          " AND state IN ('pending', 'in_flight', 'unknown') ORDER BY created_at LIMIT 1", (tenant, task_id, cls))
    if blocking is not None and blocking["idempotency_key"] == key:  # the identical request, committed meanwhile: replay it
        return {"execute": False, "effect": _expire_lease_if_due(conn, p, blocking)}
    if blocking is not None:
        blocking = _expire_lease_if_due(conn, p, blocking)
        raise HQError(409, "effect_unresolved", tenant=tenant, task=task_id, blocking_effect_id=blocking["effect_id"],
                      blocking_state=blocking["state"], action_class=cls)
    override = None
    if fp is not None:
        biz.lock(conn, tenant, fp[0], fp[1])   # after the class lock, always in this order (the legacy path takes only this one)
        override = biz.guard(conn, p, tenant=tenant, kind=fp[0], fp=fp[1], payload_digest=payload_digest, task_id=task_id)
    reasons = preflight_reasons(conn, p.agent_id, tenant, task_id)
    if reasons:
        raise HQError(423, "effect_paused", tenant=tenant, task=task_id, reasons=reasons)
    try:
        with conn.transaction():
            row = _one(conn, f"INSERT INTO hq.effects (tenant_id, idempotency_key, agent_id, task_id, step, action_class, payload_digest,"
                             f" approval_request_id, lease_until) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))"
                             f" ON CONFLICT (tenant_id, idempotency_key) DO NOTHING RETURNING {_EFFECT_COLS}",
                       (tenant, key, p.agent_id, task_id, step, cls, payload_digest, approval_request_id, float(lease_seconds)))
    except psycopg.errors.UniqueViolation as exc:
        if _is_class_conflict(exc):  # another effect of the class was reserved concurrently (another agent or payload)...
            again = replay()         # ...unless it is this very request (same key): then it is a replay, not a conflict
            if again is not None:
                return again
            raise HQError(409, "effect_unresolved", tenant=tenant, task=task_id, action_class=cls) from None
        raise
    if row is None:  # lost a race: someone reserved it between our read and our insert (their row is committed now)
        again = replay()
        if again is None:
            raise HQError(409, "idempotency_conflict", tenant=tenant, task=task_id)
        return again
    if approval_request_id is not None:  # consumed in the SAME transaction: an approval can never back two effects
        verify_and_consume(conn, p, tenant=tenant, request_id=approval_request_id, task_id=task_id,
                           action=action or step, payload_digest=payload_digest)
    fp_row = None
    if fp is not None:
        fp_row = _one(conn, "INSERT INTO hq.business_fingerprints (tenant_id, kind, fingerprint, action_class, source, effect_id, task_id,"
                            " agent_id, payload_digest, override_id, created_by) VALUES (%s, %s, %s, %s, 'effect', %s, %s, %s, %s, %s, %s)"
                            " RETURNING fingerprint_id, kind, fingerprint, override_id",
                      (tenant, fp[0], fp[1], cls, row["effect_id"], task_id, p.agent_id, payload_digest, override, p.short_ref))
    _set_task_effect_status(conn, tenant, task_id, "pending")
    audit(conn, p, "effect.reserve", "pending", tenant=tenant, task=task_id, digest=payload_digest, effect=row["effect_id"],
          risk="external-effect", detail={"step": step, "key": key, "class": cls,
                                          **({"fingerprint": fp[1], "kind": fp[0], "override": override} if fp else {})})
    return {"execute": True, "effect": row, **({"business": fp_row} if fp_row else {})}


def _expire_lease_if_due(conn: psycopg.Connection, p: Principal, eff: dict) -> dict:
    if eff["state"] not in ("pending", "in_flight"):
        return eff
    row = _one(conn, f"UPDATE hq.effects SET state = 'unknown', last_error = 'lease_expired' WHERE tenant_id = %s AND effect_id = %s"
                     f" AND state IN ('pending', 'in_flight') AND lease_until < now() RETURNING {_EFFECT_COLS}",
               (eff["tenant_id"], eff["effect_id"]))
    if row is None:
        return eff
    _set_task_effect_status(conn, row["tenant_id"], row["task_id"], "unknown")
    audit(conn, p, "effect.unknown", "lease_expired", tenant=row["tenant_id"], task=row["task_id"], effect=row["effect_id"])
    return row


def _check_bound(eff: dict, bound_task: UUID | str | None) -> None:
    if bound_task is not None and eff["task_id"] != str(bound_task).lower():
        raise HQError(409, "effect_not_bound", tenant=eff["tenant_id"])


def _effect_for_update(conn: psycopg.Connection, p: Principal, tenant: str, effect_id: UUID,
                       bound_task: UUID | str | None = None) -> dict:
    eff = _one(conn, f"SELECT {_EFFECT_COLS} FROM hq.effects WHERE tenant_id = %s AND effect_id = %s"
                     " AND hq.agent_can_access(tenant_id, 'read') AND (hq.is_owner() OR agent_id = hq.current_agent()) FOR UPDATE",
               (tenant, effect_id))
    if eff is None:
        raise HQError(404, "effect_not_found", tenant=tenant)
    _check_bound(eff, bound_task)
    return eff


def get_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, bound_task: UUID | str | None = None) -> dict:
    eff = _one(conn, f"SELECT {_EFFECT_COLS} FROM hq.effects WHERE tenant_id = %s AND effect_id = %s"
                     " AND hq.agent_can_access(tenant_id, 'read') AND (hq.is_owner() OR agent_id = hq.current_agent())",
               (tenant, effect_id))
    if eff is None:
        raise HQError(404, "effect_not_found", tenant=tenant)
    _check_bound(eff, bound_task)
    return eff


def _effect_update(conn: psycopg.Connection, p: Principal, tenant: str, eff: dict, sets: str, params: tuple, *, task_status: str,
                   action: str, outcome: str) -> dict:
    try:
        with conn.transaction():
            row = _one(conn, f"UPDATE hq.effects SET {sets} WHERE tenant_id = %s AND effect_id = %s RETURNING {_EFFECT_COLS}",
                       (*params, tenant, eff["effect_id"]))
    except psycopg.errors.CheckViolation:
        raise HQError(409, "illegal_effect_transition", tenant=tenant, task=eff["task_id"], state=eff["state"]) from None
    except psycopg.errors.UniqueViolation as exc:
        if _is_class_conflict(exc):
            raise HQError(409, "effect_unresolved", tenant=tenant, task=eff["task_id"], action_class=eff["action_class"]) from None
        raise
    _set_task_effect_status(conn, tenant, row["task_id"], task_status)
    audit(conn, p, action, outcome, tenant=tenant, task=row["task_id"], effect=row["effect_id"], digest=row["payload_digest"])
    return row


_OPEN = ("pending", "in_flight")


def mark_in_flight(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, lease_seconds: int = 300,
                   bound_task: UUID | str | None = None) -> dict:
    """The broker claims the effect immediately before sending it. Exactly one caller wins pending -> in_flight (row lock); the
    send permission is THIS transition, whoever reserved. Holds / kill switch / budget are re-checked here (423)."""
    require_broker(p)
    eff = _effect_for_update(conn, p, tenant, effect_id, bound_task)
    eff = _expire_lease_if_due(conn, p, eff)
    if eff["state"] != "pending":
        raise HQError(409, "effect_not_pending", tenant=tenant, task=eff["task_id"], state=eff["state"])
    reasons = preflight_reasons(conn, p.agent_id, tenant, UUID(eff["task_id"]))
    if reasons:
        raise HQError(423, "effect_paused", tenant=tenant, task=eff["task_id"], reasons=reasons)
    return _effect_update(conn, p, tenant, eff, "state = 'in_flight', lease_until = now() + make_interval(secs => %s)",
                          (float(lease_seconds),), task_status="in_flight", action="effect.in_flight", outcome="in_flight")


def confirm_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, effect_ref: str,
                   bound_task: UUID | str | None = None) -> dict:
    require_broker(p)
    eff = _effect_for_update(conn, p, tenant, effect_id, bound_task)
    if eff["state"] == "confirmed" and eff["effect_ref"] == effect_ref:
        return eff  # idempotent confirmation
    if eff["state"] not in _OPEN:
        raise HQError(409, "effect_not_pending", tenant=tenant, task=eff["task_id"], state=eff["state"])
    return _effect_update(conn, p, tenant, eff, "state = 'confirmed', effect_ref = %s", (effect_ref,), task_status="confirmed",
                          action="effect.confirm", outcome="confirmed")


def mark_unknown(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, error: str,
                 bound_task: UUID | str | None = None) -> dict:
    """Agents and the broker may both say "we do not know": it only ever makes the ledger more conservative."""
    require_executor(p)
    eff = _effect_for_update(conn, p, tenant, effect_id, bound_task)
    if eff["state"] == "unknown":
        return eff
    if eff["state"] not in _OPEN:
        raise HQError(409, "effect_not_pending", tenant=tenant, task=eff["task_id"], state=eff["state"])
    return _effect_update(conn, p, tenant, eff, "state = 'unknown', last_error = %s", (error[:200],), task_status="unknown",
                          action="effect.unknown", outcome="unknown")


def fail_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, error: str,
                bound_task: UUID | str | None = None) -> dict:
    """Broker only, and only for a DEFINITE failure (the provider said no / the request provably never left). Anything uncertain
    is mark_unknown. A failed effect is retried only after the owner reconciles it to not_found."""
    require_broker(p)
    eff = _effect_for_update(conn, p, tenant, effect_id, bound_task)
    if eff["state"] not in _OPEN:
        raise HQError(409, "effect_not_pending", tenant=tenant, task=eff["task_id"], state=eff["state"])
    return _effect_update(conn, p, tenant, eff, "state = 'failed', last_error = %s", (error[:200],), task_status="failed",
                          action="effect.fail", outcome="failed")


def reconcile_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, result: str,
                     found_ref: str | None) -> dict:
    """The reconciler (owner principal in this prototype) looked at the external system: found -> confirmed with its ref;
    not_found -> not_found (which, and only which, re-opens the retry path). Applies to unknown AND failed effects (R4 P3: a
    failure an executor reported is not trusted on its own for a retry)."""
    require_owner(p)
    eff = _effect_for_update(conn, p, tenant, effect_id)
    if eff["state"] not in ("unknown", "failed"):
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


def retry_effect(conn: psycopg.Connection, p: Principal, *, tenant: str, effect_id: UUID, lease_seconds: int = 600,
                 bound_task: UUID | str | None = None) -> dict:
    """Broker only, and only from not_found (i.e. after the owner reconciled). Back to pending, attempt + 1 (max 3); the broker
    then claims it with mark_in_flight like any reservation."""
    require_broker(p)
    eff = _effect_for_update(conn, p, tenant, effect_id, bound_task)
    if eff["state"] == "unknown":
        raise HQError(409, "effect_unknown_requires_reconcile", tenant=tenant, task=eff["task_id"])
    if eff["state"] == "failed":
        raise HQError(409, "effect_requires_owner_reconcile", tenant=tenant, task=eff["task_id"])
    if eff["state"] != "not_found":
        raise HQError(409, "effect_not_retryable", tenant=tenant, task=eff["task_id"], state=eff["state"])
    if eff["attempt"] >= EFFECT_MAX_ATTEMPTS:
        raise HQError(409, "effect_max_attempts", tenant=tenant, task=eff["task_id"])
    reasons = preflight_reasons(conn, p.agent_id, tenant, UUID(eff["task_id"]))
    if reasons:
        raise HQError(423, "effect_paused", tenant=tenant, task=eff["task_id"], reasons=reasons)
    fp = _one(conn, "SELECT kind, fingerprint FROM hq.business_fingerprints WHERE tenant_id = %s AND effect_id = %s",
              (tenant, effect_id))
    if fp is not None:   # P2-C: while this effect was not_found another task may have done the same operation
        biz.lock(conn, tenant, fp["kind"], fp["fingerprint"])
        biz.guard(conn, p, tenant=tenant, kind=fp["kind"], fp=fp["fingerprint"], payload_digest=eff["payload_digest"],
                  task_id=eff["task_id"], exclude_effect=effect_id)
    row = _effect_update(conn, p, tenant, eff,
                         "state = 'pending', attempt = attempt + 1, effect_ref = NULL, last_error = NULL,"
                         " lease_until = now() + make_interval(secs => %s)", (float(lease_seconds),),
                         task_status="pending", action="effect.retry", outcome="pending")
    return {"execute": True, "effect": row}


def sweep_effect_leases(conn: psycopg.Connection, p: Principal) -> int:
    require_owner(p)
    rows = _all(conn, "UPDATE hq.effects SET state = 'unknown', last_error = 'lease_expired' WHERE state IN ('pending', 'in_flight')"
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


def _dec(d: Decimal) -> str:
    """A decimal without trailing zeros (the ledger mixes numeric(12,6) samples and numeric(20,10) model events)."""
    d = d.normalize()
    return "0" if d == 0 else format(d, "f")


def _budget_rows(conn: psycopg.Connection, agent_id: str, extra: Decimal = Decimal(0)) -> list[dict]:
    out = []
    for r in conn.execute("SELECT scope_kind, agent_id, period, cap_usd, spent_usd FROM hq.budget_status(%s)", (agent_id,)).fetchall():
        cap, spent = Decimal(r[3]), Decimal(r[4]) - extra
        pct = (spent / cap * 100) if cap > 0 else Decimal(100)
        out.append({"scope_kind": r[0], "agent_id": r[1], "period": r[2], "cap_usd": str(cap), "spent_usd": _dec(spent),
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
    """Owner- and broker-recorded usage is authoritative (budgets enforce it). Gateway-recorded usage is ADVISORY (R4 H2: a
    gateway key on the TD-A host can be used to forge or omit it): stored as `agent:<id>`, never counted by hq.budget_status."""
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
    return {**status, "crossed": crossed, "advisory": p.is_gateway_agent}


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
            reasons.append(g.get("reason", "no_active_grant"))
    return {"decision": "deny" if reasons else "allow", "reasons": reasons, "tenant_id": tenant,
            "task_id": str(task_id) if task_id else None}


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
    return _all(conn, f"SELECT {_HOLD_COLS} FROM hq.oversight_holds WHERE hq.oversight_can_see(tenant_id)"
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
                      " WHERE hq.oversight_can_see(a.tenant_id) AND (NOT %s OR k.alert_id IS NULL) ORDER BY a.seq DESC LIMIT 200",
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
    g = _one(conn, "SELECT * FROM hq.gateway_events_verify()")
    return {"audit_events": a, "oversight_alerts": o, "gateway_tool_events": g, "ok": bool(a["ok"] and o["ok"] and g["ok"])}


def list_audit(conn: psycopg.Connection, p: Principal, *, limit: int) -> list[dict]:
    require_oversight_reader(p)
    return _all(conn, "SELECT seq, at, actor, gateway, agent_id, tenant_id, task_id, action, risk, params_digest, outcome, effect_id,"
                      " detail, encode(hash, 'hex') AS hash FROM hq.audit_events WHERE hq.oversight_can_see(tenant_id)"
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


# ── R1.1: task <-> session binding (lab finding E-16) ──────────────────────────────────────────────────────────────────
BINDING_TTL_DEFAULT = 3600
_SQLSTATE_MAP = {"HQ403": (403, "tenant_forbidden"), "HQ404": (404, "task_not_found"), "HQ409": (409, None),
                 "HQ422": (422, None), "HQ429": (429, None)}


def bind_session(conn: psycopg.Connection, p: Principal, *, agent_id: str, session_key: str, tenant: str, task_id: UUID,
                 ttl_seconds: int | None, gateway: str | None = None) -> dict:
    """Owner / control-plane only: written when the CP wakes `agent_id` for `task_id` through the gateway's /hooks with the
    session key it chose (`hook:hq:<id>`). Idempotent for the same task; a live binding to another task is a 409.
    Phase 4 (M9): the dispatcher principal too, and in SQL only for a task with a PENDING dispatch to exactly that agent."""
    if not p.is_dispatcher:
        require_owner(p)
    td = conn.execute("SELECT trust_domain FROM hq.agents WHERE agent_id = %s", (agent_id,)).fetchone()
    if td is None or td[0] is None:
        raise HQError(422, "agent_has_no_gateway", tenant=tenant)
    if gateway is not None and gateway != td[0]:
        raise HQError(422, "gateway_mismatch", tenant=tenant)
    try:
        with conn.transaction():
            r = conn.execute("SELECT * FROM hq.bind_session(%s, %s, %s, %s, %s)",
                             (agent_id, session_key, tenant, task_id, ttl_seconds or BINDING_TTL_DEFAULT)).fetchone()
    except psycopg.Error as exc:
        state = getattr(exc, "sqlstate", None)
        if state in _SQLSTATE_MAP:
            status, code = _SQLSTATE_MAP[state]
            if state == "HQ409" and "not assigned" in str(exc):
                code = "task_not_assigned_to_agent"
            elif state == "HQ409":
                code = "session_already_bound"
            elif state == "HQ422" and "session key" in str(exc):
                code = "session_key_not_hook_hq"
            elif state == "HQ422" and "ttl" in str(exc):
                code = "binding_ttl_out_of_range"
            elif state == "HQ422":
                code = "binding_invalid"
            raise HQError(status, code, tenant=tenant, task=task_id) from None
        raise
    row = _one(conn, "SELECT binding_id, agent_id, gateway, session_key, tenant_id, task_id, bound_by, bound_at, expires_at"
                     " FROM hq.session_bindings WHERE binding_id = %s", (r[0],))
    if r[1]:
        audit(conn, p, "session.bind", "bound", tenant=tenant, task=task_id,
              detail={"binding": row["binding_id"], "agent": agent_id, "gateway": row["gateway"]})
    return {"created": bool(r[1]), "binding": row}


def unbind_session(conn: psycopg.Connection, p: Principal, *, binding_id: UUID) -> dict:
    require_owner(p)
    if not conn.execute("SELECT hq.unbind_session(%s)", (binding_id,)).fetchone()[0]:
        raise HQError(404, "binding_not_live")
    audit(conn, p, "session.unbind", "revoked", detail={"binding": str(binding_id)})
    return {"binding_id": str(binding_id), "revoked": True}


_LIVE_BINDING = ("SELECT b.binding_id, b.agent_id, b.gateway, b.session_key, b.tenant_id, b.task_id, b.bound_at, b.expires_at"
                 " FROM hq.session_bindings b JOIN hq.tasks t ON t.tenant_id = b.tenant_id AND t.task_id = b.task_id"
                 " WHERE b.agent_id = %(a)s AND b.superseded_at IS NULL AND b.revoked_at IS NULL AND b.expires_at > now()"
                 "   AND t.state NOT IN ('proposed', 'done', 'failed', 'cancelled') AND t.assignee = b.agent_id"
                 "   AND (hq.is_owner() OR (b.agent_id = hq.current_agent() AND b.gateway = hq.current_gateway()"
                 "                          AND hq.agent_can_access(b.tenant_id, 'read')))")


def get_session_binding(conn: psycopg.Connection, p: Principal, *, agent_id: str, session_key: str) -> dict:
    """Gateway lookup by (agent, host session key). The reply echoes the session key exactly as asked (the plugin checks it).
    Not bound / expired / task finished / tenant access gone / another gateway's binding -> 404 session_not_bound."""
    if p.is_owner:
        raise HQError(403, "gateway_principals_only")
    if p.agent_id != agent_id:
        raise HQError(403, "binding_of_another_agent")
    row = _one(conn, _LIVE_BINDING + " AND b.session_key = hq.logical_hook_key(%(a)s, %(k)s)", {"a": agent_id, "k": session_key})
    if row is None:
        raise HQError(404, "session_not_bound")
    return {"agent_id": agent_id, "session_key": session_key, "tenant_id": row["tenant_id"], "task_id": row["task_id"],
            "bound_at": row["bound_at"], "expires_at": row["expires_at"], "binding_id": row["binding_id"], "gateway": row["gateway"]}


# ── R1.1: gateway tool-call audit export ───────────────────────────────────────────────────────────────────────────────
def _skd(session_key: str) -> str:
    return hashlib.sha256(session_key.encode()).hexdigest()[:32]


def append_gateway_event(conn: psycopg.Connection, p: Principal, *, event: dict) -> dict:
    """after_tool_call metadata from a gateway (plugin exporter). Agent and gateway come from the signature; a reported
    agent_id / gateway must match it. Tenant/task come from the agent's live session binding when the event's session key
    (raw or digest) resolves to one; otherwise a reported tenant_id is access-checked and FK-checked."""
    if p.is_owner:
        raise HQError(403, "gateway_principals_only")
    if event.get("agent_id") not in (None, p.agent_id):
        raise HQError(403, "event_of_another_agent")
    if event.get("gateway") not in (None, p.gateway):
        raise HQError(403, "event_of_another_gateway")
    tool = event["tool"]
    if p.agent_id == "main" and not tool.startswith(("hq__", "broker__")):
        raise HQError(403, "main_exports_governed_tools_only")
    skd = event.get("session_key_digest")
    if event.get("session_key") is not None:
        computed = _skd(event["session_key"])
        if skd is not None and skd != computed:
            raise HQError(422, "session_key_digest_mismatch")
        skd = computed
    binding = None
    if skd is not None:
        for b in _all(conn, _LIVE_BINDING, {"a": p.agent_id}):
            if skd in (_skd(b["session_key"]), _skd(f"agent:{p.agent_id}:{b['session_key']}")):
                binding = b
                break
    if binding is None and p.gateway == "TD-A" and p.agent_id != "main":
        # R4 H2: a forged TD-A export must at least present a live binding of the asserted agent
        raise HQError(403, "session_binding_required", tenant=event.get("tenant_id"))
    tenant, task = event.get("tenant_id"), (str(event["task_id"]).lower() if event.get("task_id") else None)
    claimed = None
    if binding is not None:
        if tenant is not None and tenant != binding["tenant_id"]:
            raise HQError(409, "tenant_not_bound", tenant=tenant)
        if task is not None and task != binding["task_id"]:
            claimed = task               # evidence of a call about another task: recorded, never attributed to it
        tenant, task = binding["tenant_id"], binding["task_id"]
    elif task is not None and tenant is None:
        claimed, task = task, None       # cannot be verified without a tenant: kept as an unverified claim only
    if tenant is not None and not _tenant_access(conn, tenant, "read"):
        raise HQError(403, "tenant_forbidden", tenant=tenant)
    if task is not None and _one(conn, "SELECT 1 AS x FROM hq.tasks WHERE tenant_id = %s AND task_id = %s", (tenant, task)) is None:
        claimed, task = task, None
    try:
        with conn.transaction():
            r = conn.execute("SELECT * FROM hq.gateway_event_append(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                             (tool, event["risk"], event["params_digest"], event["outcome"], event.get("run_id"),
                              event.get("tool_call_id"), skd, binding["binding_id"] if binding else None, tenant, task, claimed,
                              event.get("duration_ms"), event.get("at"))).fetchone()
    except psycopg.Error as exc:
        if getattr(exc, "sqlstate", None) == "HQ429":
            raise HQError(429, "gateway_audit_rate_limited") from None
        if isinstance(exc, psycopg.errors.InsufficientPrivilege):
            raise HQError(403, "tenant_forbidden", tenant=tenant) from None
        raise
    return {"seq": r[0], "duplicate": bool(r[1]), "bound": binding is not None, "tenant_id": tenant, "task_id": task,
            "claimed_task_id": claimed}


def list_gateway_events(conn: psycopg.Connection, p: Principal, *, limit: int) -> list[dict]:
    require_oversight_reader(p)
    return _all(conn, "SELECT seq, at, client_at, gateway, agent_id, tool, risk, params_digest, outcome, run_id, tool_call_id,"
                      " session_key_digest, binding_id, tenant_id, task_id, claimed_task_id, duration_ms, encode(hash, 'hex') AS hash"
                      " FROM hq.gateway_tool_events WHERE hq.oversight_can_see(tenant_id) ORDER BY seq DESC LIMIT %s", (limit,))


# ── R1.2: broker audit events (R4 M8) ──────────────────────────────────────────────────────────────────────────────────
def broker_event(conn: psycopg.Connection, p: Principal, *, tenant: str | None, task_id: str | None, event: str, outcome: str,
                 effect_id: UUID | None, params_digest: str | None, risk: str | None) -> dict:
    if not p.is_broker:
        raise HQError(403, "broker_principal_only", tenant=tenant)
    if effect_id is not None:
        if tenant is None:
            raise HQError(422, "tenant_required")
        get_effect(conn, p, tenant=tenant, effect_id=effect_id, bound_task=task_id)
    try:
        with conn.transaction():
            seq = conn.execute("SELECT hq.broker_event_append(%s, %s, %s, %s, %s, %s, %s)",
                               (event, outcome, tenant, task_id, effect_id, params_digest, risk)).fetchone()[0]
    except psycopg.Error as exc:
        state = getattr(exc, "sqlstate", None)
        if state == "HQ429":
            raise HQError(429, "broker_audit_rate_limited", tenant=tenant) from None
        if state == "HQ422":
            raise HQError(422, "broker_event_invalid", tenant=tenant) from None
        if isinstance(exc, psycopg.errors.InsufficientPrivilege):
            raise HQError(403, "tenant_forbidden", tenant=tenant) from None
        raise
    return {"seq": seq}


# ── R1.2: chain heads for external anchoring (R4 L6) ───────────────────────────────────────────────────────────────────
def audit_heads(conn: psycopg.Connection, p: Principal, *, anchors: dict[str, dict]) -> dict:
    """Owner only. Latest head (seq + hash) and row count per hash chain, to be stored OUTSIDE this database (the owner's
    device, a notary, a git note). Given a previously stored anchor {seq, hash, rows?} per chain, detects tail truncation (the
    anchored row is gone and the head is behind it), a removed anchored row, and a rewritten one; full-chain verification is
    included, so "ok" means: the chain verifies from the first row AND still contains the anchored row unchanged."""
    require_owner(p)
    heads = {r["chain"]: r for r in _all(conn, "SELECT * FROM hq.chain_heads()")}
    verify = verify_chains(conn, p)
    checks: dict[str, dict] = {}
    for chain, a in anchors.items():
        h = heads[chain]
        cur = conn.execute("SELECT hq.chain_hash_at(%s, %s)", (chain, a["seq"])).fetchone()[0]
        if h["head_seq"] is None or a["seq"] > h["head_seq"] or (a.get("rows") is not None and h["rows_count"] < a["rows"]):
            status = "truncated"
        elif cur is None:
            status = "anchor_row_missing"
        elif cur != a["hash"]:
            status = "anchor_mismatch"
        else:
            status = "ok"
        checks[chain] = {"status": status, "anchor_seq": a["seq"], "head_seq": h["head_seq"], "rows": h["rows_count"]}
    ok = bool(verify["ok"]) and all(c["status"] == "ok" for c in checks.values())
    return {"heads": {c: {"rows": heads[c]["rows_count"], "head_seq": heads[c]["head_seq"], "head_hash": heads[c]["head_hash"]}
                      for c in CHAINS},
            "anchors": checks, "chains_verify": {c: bool(verify[c]["ok"]) for c in CHAINS}, "ok": ok}
