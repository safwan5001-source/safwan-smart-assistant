"""/internal/v1/hq/* - the HQ control plane API (LOCAL PROTOTYPE).

Mounted ONLY when HQ_CONTROL_PLANE_ENABLED is truthy at import time (app/main.py); every route also re-checks the flag per request
(app/hq/auth.py -> 404). Under /internal, like every private route of this API: no public domain, body ceilings from
BodyLimitMiddleware, and a signature on every call (owner = existing BFF HMAC; gateways = their own HMAC keys).

Parameterised reads are POST with a JSON body (the BFF never sends query strings). Every refusal (403/404/409/422/423/429) is
written to the hash-chained audit trail in its own transaction, so a refused attempt leaves evidence even though its own
transaction rolled back.

R1.2 (independent review R4): gateway principals and the BROKER act only inside their LIVE session binding on every tenant-data
route (`session_key` in the body -> tenant/task derived server-side, `store.resolve_scope`); `main` without a binding must name
the tenant. The broker may call only the routes in `auth.BROKER_ROUTES` (403 broker_route_forbidden elsewhere).
"""
from __future__ import annotations

import logging
import re
import sys
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import store
from .auth import BROKER_ROUTES, Principal, require_hq_principal  # noqa: F401 - BROKER_ROUTES names endpoints below
from .db import ScopeRefused, hq_transaction
from ..config import get_settings
from ..db.connection import DatabaseUnavailable, connect_runtime

log = logging.getLogger("safwan.hq")
router = APIRouter(prefix="/internal/v1/hq", include_in_schema=False)

TENANT = r"^[a-z][a-z0-9-]{1,47}$"
AGENT = r"^[a-z][a-z0-9_-]{1,31}$"
HEX64 = r"^[0-9a-f]{64}$"
STEP = r"^[A-Za-z0-9_.:-]{1,80}$"
ACTION = r"^[a-z][a-z0-9_.:-]{1,79}$"
OPERATION = r"^[a-z][a-z0-9_.:-]{0,78}\*?$"
REF = r"^[A-Za-z0-9_.:/#@+=-]{1,200}$"
HOST_SESSION_KEY = r"^[A-Za-z0-9:_.-]{1,200}$"   # what the gateway's tool context carries (same rule as the engine's contract mock)


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Bound(_M):
    """The caller's host session key. Required for every gateway principal except `main`, and for the broker (except when it
    acts for `main` without a binding); never sent by the owner. Tenant / task then come from the live binding."""
    session_key: str | None = Field(default=None, pattern=HOST_SESSION_KEY)


def _scope(c: psycopg.Connection, p: Principal, body: Any, *, need_tenant: bool = True, need_task: bool = False) -> store.Scope:
    return store.resolve_scope(c, p, session_key=getattr(body, "session_key", None), tenant=getattr(body, "tenant_id", None),
                               task_id=getattr(body, "task_id", None), need_tenant=need_tenant, need_task=need_task)


def _bound_task(p: Principal, s: store.Scope) -> str | None:
    return None if p.is_owner else s.task_id


def _run(principal: Principal, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    op = sys._getframe(1).f_code.co_name.removeprefix("hq_")  # the endpoint's name, for the refusal audit  # noqa: SLF001
    settings = get_settings()
    try:
        conn = connect_runtime(settings.database_url, production=settings.is_production, application_name="safwan-hq")
    except DatabaseUnavailable:
        raise HTTPException(status_code=503, detail={"code": "hq_db_unavailable"}) from None
    try:
        try:
            with hq_transaction(conn, principal):
                return fn(conn, principal, *args, **kwargs)
        except store.HQError as e:
            _audit_refusal(conn, principal, op, e.code, e.tenant, e.task)
            raise HTTPException(status_code=e.status, detail={"code": e.code, **store._plain(e.extra)}) from None
        except ScopeRefused as e:
            _audit_refusal(conn, principal, op, e.code, None, None)
            raise HTTPException(status_code=403, detail={"code": e.code}) from None
        except psycopg.errors.InsufficientPrivilege:
            _audit_refusal(conn, principal, op, "forbidden", None, None)
            raise HTTPException(status_code=403, detail={"code": "forbidden"}) from None
        except (psycopg.errors.CheckViolation, psycopg.errors.UniqueViolation, psycopg.errors.ForeignKeyViolation,
                psycopg.errors.NotNullViolation):
            _audit_refusal(conn, principal, op, "constraint_violation", None, None)
            raise HTTPException(status_code=409, detail={"code": "constraint_violation"}) from None
        except psycopg.Error as exc:
            log.error("hq database error in %s: %s", op, type(exc).__name__)  # no SQL text, no parameters
            raise HTTPException(status_code=503, detail={"code": "hq_db_error"}) from None
    finally:
        conn.close()


def _audit_refusal(conn: psycopg.Connection, p: Principal, op: str, code: str, tenant: str | None, task: Any) -> None:
    try:
        with conn.transaction():
            conn.execute("SELECT hq.audit_append(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                         (p.short_ref, p.gateway, p.agent_id, tenant, task, "refused." + (op if re.fullmatch(r"[a-z0-9_]{1,60}", op) else "call"), None, None,
                          ("refused:" + code)[:60], None, Jsonb({})))
    except psycopg.Error as exc:  # best effort: the refusal itself is already decided
        log.error("hq refusal audit failed: %s", type(exc).__name__)


def _no_td_a(principal: Principal = Depends(require_hq_principal)) -> Principal:
    """Oversight endpoints: main (and every TD-A agent) can never call them, whatever the endpoint does next."""
    if principal.gateway == "TD-A":
        raise HTTPException(status_code=403, detail={"code": "oversight_endpoint_forbidden"})
    return principal


# ── registry & tenancy ─────────────────────────────────────────────────────────────────────────────────────────────────
@router.get("/agents")
def hq_agents(p: Principal = Depends(require_hq_principal)) -> dict:
    return {"agents": _run(p, lambda c, _p: store.list_agents(c))}


class ReadinessIn(_M):
    agent_id: str = Field(pattern=AGENT)
    readiness: Literal["target", "lab", "restricted", "active", "paused", "degraded"]


@router.post("/agents/readiness")
def hq_readiness(body: ReadinessIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, store.set_readiness, body.agent_id, body.readiness)


@router.get("/tenants")
def hq_tenants(p: Principal = Depends(require_hq_principal)) -> dict:
    return {"tenants": _run(p, lambda c, _p: store.list_tenants(c))}


class TenantIn(_M):
    tenant_id: str = Field(pattern=TENANT)
    display_name: str = Field(min_length=1, max_length=100)
    sector: str | None = Field(default=None, max_length=60)


@router.post("/tenants")
def hq_tenant_create(body: TenantIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, store.create_tenant, body.tenant_id, body.display_name, body.sector)


class AccessIn(_M):
    agent_id: str = Field(pattern=AGENT)
    tenant_id: str = Field(pattern=TENANT)
    access: Literal["read", "draft", "write"] | None


@router.post("/tenants/access")
def hq_tenant_access(body: AccessIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, store.set_tenant_access, body.agent_id, body.tenant_id, body.access)


# ── tasks ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
class TaskIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    title: str = Field(min_length=1, max_length=300)
    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9_.:-]{8,128}$")
    assignee: str | None = Field(default=None, pattern=AGENT)
    parent_task_id: UUID | None = None
    project_id: UUID | None = None
    due_at: datetime | None = None
    kind: Literal["work", "evidence_request", "remediation_request"] = "work"


@router.post("/tasks")
def hq_task_create(body: TaskIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        if pp.is_overseer and body.session_key is None:
            # R4 L5: oversight evidence / remediation REQUESTS (always `proposed`) are not tied to a TD-A wake-up: explicit
            # tenant, read access; store.create_task refuses every other kind for overseers
            if body.tenant_id is None:
                raise store.HQError(422, "tenant_required")
            s = store.Scope(body.tenant_id, None)
        else:
            s = _scope(c, pp, body)
        return store.create_task(c, pp, tenant=s.tenant, title=body.title, idempotency_key=body.idempotency_key,
                                 assignee=body.assignee, parent_task_id=body.parent_task_id, project_id=body.project_id,
                                 due_at=body.due_at, kind=body.kind)
    return _run(p, run)


class TaskRef(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    task_id: UUID | None = None


@router.post("/tasks/get")
def hq_task_get(body: TaskRef, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_task=True)
        return store.get_task(c, pp, s.tenant, s.task_uuid)
    return _run(p, run)


class TaskListIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    assignee: str | None = Field(default=None, pattern=AGENT)
    state: str | None = Field(default=None, pattern=r"^[a-z_]{4,20}$")
    title: str | None = Field(default=None, max_length=300)


@router.post("/tasks/list")
def hq_task_list(body: TaskListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> list[dict]:
        s = _scope(c, pp, body, need_tenant=not pp.is_owner)   # a gateway never gets a merged multi-tenant list
        return store.list_tasks(c, pp, tenant=s.tenant, assignee=body.assignee, state=body.state, title=body.title)
    return {"tasks": _run(p, run)}


class TransitionIn(TaskRef):
    to_state: Literal["proposed", "queued", "assigned", "in_progress", "awaiting_approval", "effect_pending", "effect_unknown",
                      "review", "done", "failed", "blocked", "escalated", "cancelled"]
    assignee: str | None = Field(default=None, pattern=AGENT)
    note: str | None = Field(default=None, max_length=200)


@router.post("/tasks/transition")
def hq_task_transition(body: TransitionIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_task=True)
        return store.transition_task(c, pp, tenant=s.tenant, task_id=s.task_uuid, to_state=body.to_state, assignee=body.assignee,
                                     note=body.note)
    return _run(p, run)


# ── grants ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
class GrantIn(_M):
    tenant_id: str = Field(pattern=TENANT)
    grantee: str = Field(pattern=AGENT)
    operations: list[str] = Field(min_length=1, max_length=32)
    task_ids: list[UUID] = Field(default_factory=list, max_length=50)
    caps: dict[str, int | float] = Field(default_factory=dict, max_length=8)
    ttl_seconds: int = Field(ge=60, le=30 * 24 * 3600)


@router.post("/grants")
def hq_grant_issue(body: GrantIn, p: Principal = Depends(require_hq_principal)) -> dict:
    if not all(re.fullmatch(OPERATION, o) for o in body.operations):
        raise HTTPException(status_code=422, detail={"code": "bad_operation"})
    return _run(p, lambda c, pp: store.issue_grant(c, pp, tenant=body.tenant_id, grantee=body.grantee, operations=body.operations,
                                                    task_ids=body.task_ids, caps=body.caps, ttl_seconds=body.ttl_seconds))


class GrantRevokeIn(_M):
    tenant_id: str = Field(pattern=TENANT)
    grant_id: UUID
    reason: str = Field(min_length=1, max_length=300)


@router.post("/grants/revoke")
def hq_grant_revoke(body: GrantRevokeIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.revoke_grant(c, pp, tenant=body.tenant_id, grant_id=body.grant_id, reason=body.reason))


class GrantCheckIn(_Bound):
    agent_id: str = Field(pattern=AGENT)
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    operation: str = Field(pattern=ACTION)
    task_id: UUID | None = None


@router.post("/grants/check")
def hq_grant_check(body: GrantCheckIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body)
        return store.check_grant(c, pp, agent_id=body.agent_id, tenant=s.tenant, operation=body.operation, task_id=s.task_uuid)
    return _run(p, run)


# ── approvals ──────────────────────────────────────────────────────────────────────────────────────────────────────────
class ApprovalRequestIn(TaskRef):
    action: str = Field(pattern=ACTION)
    payload_digest: str = Field(pattern=HEX64)
    summary: dict[str, Any] = Field(max_length=40)
    ttl_seconds: int = Field(default=store.APPROVAL_TTL_DEFAULT, ge=60, le=store.APPROVAL_TTL_MAX)


@router.post("/approvals/request")
def hq_approval_request(body: ApprovalRequestIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_task=True)
        return store.request_approval(c, pp, tenant=s.tenant, task_id=s.task_uuid, action=body.action,
                                      payload_digest=body.payload_digest, summary=body.summary, ttl_seconds=body.ttl_seconds)
    return _run(p, run)


class ApprovalDecideIn(_M):
    tenant_id: str = Field(pattern=TENANT)
    request_id: UUID
    decision: Literal["approve", "deny"]


@router.post("/approvals/decide")
def hq_approval_decide(body: ApprovalDecideIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.decide_approval(c, pp, tenant=body.tenant_id, request_id=body.request_id,
                                                        decision=body.decision))


class ApprovalConsumeIn(TaskRef):
    request_id: UUID
    action: str = Field(pattern=ACTION)
    payload_digest: str = Field(pattern=HEX64)


@router.post("/approvals/consume")
def hq_approval_consume(body: ApprovalConsumeIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_task=True)
        return store.verify_and_consume(c, pp, tenant=s.tenant, request_id=body.request_id, task_id=s.task_uuid,
                                        action=body.action, payload_digest=body.payload_digest)
    return _run(p, run)


# ── effects ────────────────────────────────────────────────────────────────────────────────────────────────────────────
class ReserveIn(TaskRef):
    step: str = Field(pattern=STEP)
    payload_digest: str = Field(pattern=HEX64)
    approval_request_id: UUID | None = None
    action: str | None = Field(default=None, pattern=ACTION)
    lease_seconds: int = Field(default=600, ge=30, le=3600)


@router.post("/effects/reserve")
def hq_effect_reserve(body: ReserveIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_task=True)
        return store.reserve_effect(c, pp, tenant=s.tenant, task_id=s.task_uuid, step=body.step, payload_digest=body.payload_digest,
                                    approval_request_id=body.approval_request_id, action=body.action,
                                    lease_seconds=body.lease_seconds)
    return _run(p, run)


class EffectRef(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    effect_id: UUID


def _effect_call(p: Principal, body: EffectRef, fn: Callable[..., Any], **kwargs: Any) -> Any:
    def effect_call(c: psycopg.Connection, pp: Principal) -> Any:
        s = _scope(c, pp, body)
        return fn(c, pp, tenant=s.tenant, effect_id=body.effect_id, bound_task=_bound_task(pp, s), **kwargs)
    return effect_call


@router.post("/effects/get")
def hq_effect_get(body: EffectRef, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, _effect_call(p, body, store.get_effect))


class InFlightIn(EffectRef):
    lease_seconds: int = Field(default=300, ge=30, le=3600)


@router.post("/effects/in_flight")
def hq_effect_in_flight(body: InFlightIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, _effect_call(p, body, store.mark_in_flight, lease_seconds=body.lease_seconds))


class ConfirmIn(EffectRef):
    effect_ref: str = Field(pattern=REF)


@router.post("/effects/confirm")
def hq_effect_confirm(body: ConfirmIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, _effect_call(p, body, store.confirm_effect, effect_ref=body.effect_ref))


class ErrorIn(EffectRef):
    error: str = Field(min_length=1, max_length=200)


@router.post("/effects/unknown")
def hq_effect_unknown(body: ErrorIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, _effect_call(p, body, store.mark_unknown, error=body.error))


@router.post("/effects/fail")
def hq_effect_fail(body: ErrorIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, _effect_call(p, body, store.fail_effect, error=body.error))


class ReconcileIn(EffectRef):
    result: Literal["found", "not_found"]
    found_ref: str | None = Field(default=None, pattern=REF)


@router.post("/effects/reconcile")
def hq_effect_reconcile(body: ReconcileIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body)
        return store.reconcile_effect(c, pp, tenant=s.tenant, effect_id=body.effect_id, result=body.result, found_ref=body.found_ref)
    return _run(p, run)


@router.post("/effects/retry")
def hq_effect_retry(body: EffectRef, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, _effect_call(p, body, store.retry_effect))


@router.post("/effects/sweep")
def hq_effect_sweep(p: Principal = Depends(require_hq_principal)) -> dict:
    return {"marked_unknown": _run(p, store.sweep_effect_leases)}


# ── budgets, kill switch, preflight ────────────────────────────────────────────────────────────────────────────────────
class BudgetIn(_M):
    scope_kind: Literal["global", "agent"]
    agent_id: str | None = Field(default=None, pattern=AGENT)
    period: Literal["day", "month"]
    cap_usd: Decimal = Field(gt=0, lt=1_000_000, max_digits=12, decimal_places=4)


@router.post("/budgets")
def hq_budget_set(body: BudgetIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.set_budget(c, pp, scope_kind=body.scope_kind, agent_id=body.agent_id, period=body.period,
                                                   cap_usd=body.cap_usd))


class UsageIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    agent_id: str = Field(pattern=AGENT)
    task_id: UUID | None = None
    cost_usd: Decimal = Field(ge=0, lt=10_000, max_digits=12, decimal_places=6)
    tokens_in: int = Field(default=0, ge=0, lt=10**12)
    tokens_out: int = Field(default=0, ge=0, lt=10**12)
    tokens_cached: int = Field(default=0, ge=0, lt=10**12)
    tokens_cache_write: int = Field(default=0, ge=0, lt=10**12)


@router.post("/usage")
def hq_usage(body: UsageIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body)
        return store.record_usage(c, pp, tenant=s.tenant, agent_id=body.agent_id, cost_usd=body.cost_usd, tokens_in=body.tokens_in,
                                  tokens_out=body.tokens_out, tokens_cached=body.tokens_cached,
                                  tokens_cache_write=body.tokens_cache_write, task_id=s.task_uuid)
    return _run(p, run)


class AgentRef(_M):
    agent_id: str = Field(pattern=AGENT)


@router.post("/budget/check")
def hq_budget_check(body: AgentRef, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, store.check_budget, body.agent_id)


class KillIn(_M):
    scope: str = Field(pattern=r"^(\*|(agent|tenant):[a-z][a-z0-9_-]{1,47})$")
    active: bool
    reason: str | None = Field(default=None, max_length=300)


@router.post("/kill-switch")
def hq_kill_switch(body: KillIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.set_kill_switch(c, pp, scope=body.scope, active=body.active, reason=body.reason))


class PreflightIn(_Bound):
    agent_id: str = Field(pattern=AGENT)
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    task_id: UUID | None = None
    operation: str | None = Field(default=None, pattern=ACTION)


@router.post("/preflight")
def hq_preflight(body: PreflightIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        # R4 M3: a gateway / broker preflight always evaluates a tenant (the bound one, or main's explicit one)
        s = _scope(c, pp, body, need_tenant=not pp.is_owner)
        return store.preflight(c, pp, agent_id=body.agent_id, tenant=s.tenant, task_id=s.task_uuid, operation=body.operation)
    return _run(p, run)


# ── oversight (TD-A, i.e. main and the core agents, is refused before anything else) ──────────────────────────────────────
class HoldIn(_M):
    scope_kind: Literal["task", "agent", "tenant"]
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    task_id: UUID | None = None
    agent_id: str | None = Field(default=None, pattern=AGENT)
    reason: str = Field(min_length=1, max_length=2000)
    evidence_refs: list[str] = Field(min_length=1, max_length=20)
    ttl_seconds: int | None = None  # default 4 h; the range (60 s .. 24 h) is enforced by the store and the database


@router.post("/oversight/holds")
def hq_hold_place(body: HoldIn, p: Principal = Depends(_no_td_a)) -> dict:
    if any(len(e) > 300 for e in body.evidence_refs):
        raise HTTPException(status_code=422, detail={"code": "evidence_ref_too_long"})
    return _run(p, lambda c, pp: store.place_hold(c, pp, scope_kind=body.scope_kind, tenant=body.tenant_id, task_id=body.task_id,
                                                   agent_id=body.agent_id, reason=body.reason, evidence_refs=body.evidence_refs,
                                                   ttl_seconds=body.ttl_seconds))


class ListIn(_M):
    active_only: bool = True


@router.post("/oversight/holds/list")
def hq_hold_list(body: ListIn, p: Principal = Depends(_no_td_a)) -> dict:
    return {"holds": _run(p, lambda c, pp: store.list_holds(c, pp, active_only=body.active_only))}


class LiftIn(_M):
    hold_id: UUID
    reason: str | None = Field(default=None, max_length=500)


@router.post("/oversight/holds/lift")
def hq_hold_lift(body: LiftIn, p: Principal = Depends(_no_td_a)) -> dict:
    return _run(p, lambda c, pp: store.lift_hold(c, pp, hold_id=body.hold_id, reason=body.reason))


@router.post("/oversight/holds/sweep")
def hq_hold_sweep(p: Principal = Depends(_no_td_a)) -> dict:
    return {"expired_alerted": _run(p, store.sweep_holds)}


class FindingIn(_M):
    severity: Literal["info", "low", "medium", "high", "critical"]
    finding: str = Field(min_length=1, max_length=4000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)
    tenant_id: str | None = Field(default=None, pattern=TENANT)


@router.post("/oversight/alerts")
def hq_alert_raise(body: FindingIn, p: Principal = Depends(_no_td_a)) -> dict:
    return _run(p, lambda c, pp: store.raise_finding(c, pp, severity=body.severity, finding=body.finding,
                                                      evidence_refs=body.evidence_refs, tenant=body.tenant_id))


class AlertListIn(_M):
    unacked_only: bool = False


@router.post("/oversight/alerts/list")
def hq_alert_list(body: AlertListIn, p: Principal = Depends(_no_td_a)) -> dict:
    return {"alerts": _run(p, lambda c, pp: store.list_alerts(c, pp, unacked_only=body.unacked_only))}


class AckIn(_M):
    alert_id: UUID


@router.post("/oversight/alerts/ack")
def hq_alert_ack(body: AckIn, p: Principal = Depends(_no_td_a)) -> dict:
    return _run(p, lambda c, pp: store.ack_alert(c, pp, alert_id=body.alert_id))


@router.get("/oversight/verify")
def hq_oversight_verify(p: Principal = Depends(_no_td_a)) -> dict:
    return _run(p, store.verify_chains)


class AuditListIn(_M):
    limit: int = Field(default=50, ge=1, le=500)


@router.post("/audit/list")
def hq_audit_list(body: AuditListIn, p: Principal = Depends(_no_td_a)) -> dict:
    return {"events": _run(p, lambda c, pp: store.list_audit(c, pp, limit=body.limit))}


@router.get("/audit/verify")
def hq_audit_verify(p: Principal = Depends(_no_td_a)) -> dict:
    return _run(p, store.verify_chains)


# ── knowledge ──────────────────────────────────────────────────────────────────────────────────────────────────────────
class KnowledgeIn(_Bound):
    scope_kind: Literal["global", "tenant"]
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    domain: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,40}$")
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=20000)
    source: str = Field(min_length=1, max_length=300)
    confidence: Literal["low", "medium", "high"]
    sensitivity: Literal["public", "internal", "confidential", "restricted"]


@router.post("/knowledge/propose")
def hq_knowledge_propose(body: KnowledgeIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_tenant=body.scope_kind == "tenant")
        tenant = s.tenant if body.scope_kind == "tenant" else body.tenant_id
        return store.propose_knowledge(c, pp, scope_kind=body.scope_kind, tenant=tenant, domain=body.domain, title=body.title,
                                       body=body.body, source=body.source, confidence=body.confidence, sensitivity=body.sensitivity)
    return _run(p, run)


class KnowledgeApproveIn(_M):
    pk: int = Field(ge=1)


@router.post("/knowledge/approve")
def hq_knowledge_approve(body: KnowledgeApproveIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.approve_knowledge(c, pp, pk=body.pk))


class KnowledgeSearchIn(_Bound):
    query: str = Field(min_length=1, max_length=200)
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    domain: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]{1,40}$")


@router.post("/knowledge/search")
def hq_knowledge_search(body: KnowledgeSearchIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> list[dict]:
        s = _scope(c, pp, body, need_tenant=not pp.is_owner)   # R4 H3/P1: never several tenants in one gateway read
        return store.search_knowledge(c, pp, query=body.query, tenant=s.tenant, domain=body.domain)
    return {"records": _run(p, run)}


# ── R1.1: task <-> session binding (E-16) ──────────────────────────────────────────────────────────────────────────────
RUN_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:|-]{0,127}$"


class BindIn(_M):
    agent_id: str = Field(pattern=AGENT)
    session_key: str = Field(pattern=HOST_SESSION_KEY)   # must be hook:hq:<id> or agent:<agent_id>:hook:hq:<id> (checked in SQL)
    tenant_id: str = Field(pattern=TENANT)
    task_id: UUID
    ttl_seconds: int | None = Field(default=None, ge=60, le=86400)
    gateway: Literal["TD-A", "TD-B"] | None = None        # optional; must equal the agent's registry trust domain


@router.post("/sessions/bind")
def hq_session_bind(body: BindIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.bind_session(c, pp, agent_id=body.agent_id, session_key=body.session_key,
                                                     tenant=body.tenant_id, task_id=body.task_id, ttl_seconds=body.ttl_seconds,
                                                     gateway=body.gateway))


class BindingIn(_M):
    agent_id: str = Field(pattern=AGENT)
    session_key: str = Field(pattern=HOST_SESSION_KEY)


@router.post("/sessions/binding")
def hq_session_binding(body: BindingIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.get_session_binding(c, pp, agent_id=body.agent_id, session_key=body.session_key))


class UnbindIn(_M):
    binding_id: UUID


@router.post("/sessions/unbind")
def hq_session_unbind(body: UnbindIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.unbind_session(c, pp, binding_id=body.binding_id))


# ── R1.1: gateway tool-call audit export ───────────────────────────────────────────────────────────────────────────────
class ToolEventIn(_M):
    """The plugin's after_tool_call record (plugins/basht-hq/lib/audit-export.mjs) plus optional session_key / tenant_id.
    Metadata only: there is no free-text field."""
    tool: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.:-]{0,99}$")
    risk: str = Field(pattern=r"^[a-z][a-z0-9_()-]{0,39}$")
    params_digest: str = Field(pattern=HEX64)
    outcome: Literal["ok", "error", "unknown"]
    agent_id: str | None = Field(default=None, pattern=AGENT)
    gateway: Literal["TD-A", "TD-B"] | None = None
    run_id: str | None = Field(default=None, pattern=RUN_ID)
    tool_call_id: str | None = Field(default=None, pattern=RUN_ID)
    session_key: str | None = Field(default=None, pattern=HOST_SESSION_KEY)
    session_key_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    task_id: UUID | None = None
    duration_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    at: datetime | None = None


@router.post("/gateway/tool-events")
def hq_gateway_tool_event(body: ToolEventIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: store.append_gateway_event(c, pp, event=body.model_dump()))


@router.post("/audit/gateway-events")
def hq_gateway_events_list(body: AuditListIn, p: Principal = Depends(_no_td_a)) -> dict:
    return {"events": _run(p, lambda c, pp: store.list_gateway_events(c, pp, limit=body.limit))}


# ── R1.2: broker audit events, oversight scope, chain heads ────────────────────────────────────────────────────────────
class BrokerEventIn(_Bound):
    event: str = Field(pattern=r"^[a-z][a-z0-9_.]{1,40}$")
    outcome: str = Field(pattern=r"^[a-z][a-z0-9_:-]{0,59}$")
    effect_id: UUID | None = None
    params_digest: str | None = Field(default=None, pattern=HEX64)
    risk: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_()-]{0,39}$")
    tenant_id: str | None = Field(default=None, pattern=TENANT)


@router.post("/broker/events")
def hq_broker_event(body: BrokerEventIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_tenant=False)
        return store.broker_event(c, pp, tenant=s.tenant, task_id=s.task_id, event=body.event, outcome=body.outcome,
                                  effect_id=body.effect_id, params_digest=body.params_digest, risk=body.risk)
    return _run(p, run)


class OversightScopeIn(_M):
    agent_id: Literal["miyar", "haseen"]
    all_tenants: bool


@router.post("/oversight/scope")
def hq_oversight_scope(body: OversightScopeIn, p: Principal = Depends(_no_td_a)) -> dict:
    return _run(p, lambda c, pp: store.set_oversight_scope(c, pp, agent_id=body.agent_id, all_tenants=body.all_tenants))


class AnchorIn(_M):
    seq: int = Field(ge=1, lt=2**62)
    hash: str = Field(pattern=HEX64)
    rows: int | None = Field(default=None, ge=0, lt=2**62)


class AuditHeadsIn(_M):
    anchors: dict[Literal["audit_events", "oversight_alerts", "gateway_tool_events"], AnchorIn] = Field(default_factory=dict)


@router.post("/audit/heads")
def hq_audit_heads(body: AuditHeadsIn, p: Principal = Depends(_no_td_a)) -> dict:
    anchors = {k: v.model_dump() for k, v in body.anchors.items()}
    return _run(p, lambda c, pp: store.audit_heads(c, pp, anchors=anchors))
