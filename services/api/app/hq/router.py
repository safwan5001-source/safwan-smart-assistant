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

import json
import logging
import re
import sys
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Callable, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import business as biz
from . import cp_tools as cp_tools_mod
from . import egress as egress_mod
from . import knowledge_import as kimport
from . import quota as quota_mod
from . import org as org_mod
from . import oversight_read as oversight_read_mod
from . import dispatch as dispatch_mod
from . import visual_assets as visual_mod
from . import store
from . import usage as meter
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
    business: dict[str, Any] | None = Field(default=None, max_length=12)   # P2-C: fields for the business fingerprint


@router.post("/effects/reserve")
def hq_effect_reserve(body: ReserveIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_task=True)
        return store.reserve_effect(c, pp, tenant=s.tenant, task_id=s.task_uuid, step=body.step, payload_digest=body.payload_digest,
                                    approval_request_id=body.approval_request_id, action=body.action,
                                    lease_seconds=body.lease_seconds, business=body.business)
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


# (POST /oversight/scope, the all_tenants switch, was removed: migrations_hq/0015, owner decision 2026-12-02)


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


# ── P2 Track C (item 6): business fingerprints across tasks / agents / the legacy broker path ─────────────────────────────
class BusinessIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    business: dict[str, Any] = Field(max_length=12)


@router.post("/business/fingerprints/check")
def hq_business_check(body: BusinessIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body)
        return biz.check(c, pp, tenant=s.tenant, business=body.business)
    return _run(p, run)


class LegacyReserveIn(BusinessIn):
    proposal_ref: str = Field(pattern=REF)
    action: str = Field(pattern=ACTION)
    payload_digest: str = Field(pattern=HEX64)


@router.post("/business/fingerprints/reserve")
def hq_business_legacy_reserve(body: LegacyReserveIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body)
        return biz.legacy_reserve(c, pp, tenant=s.tenant, proposal_ref=body.proposal_ref, action=body.action,
                                  payload_digest=body.payload_digest, business=body.business)
    return _run(p, run)


class LegacyResolveIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    fingerprint_id: UUID
    outcome: Literal["confirmed", "failed", "unknown"]
    effect_ref: str | None = Field(default=None, pattern=REF)


@router.post("/business/fingerprints/resolve")
def hq_business_legacy_resolve(body: LegacyResolveIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body)
        return biz.legacy_resolve(c, pp, tenant=s.tenant, fingerprint_id=body.fingerprint_id, outcome=body.outcome,
                                  effect_ref=body.effect_ref)
    return _run(p, run)


class OverrideIn(_M):
    tenant_id: str = Field(pattern=TENANT)
    kind: Literal["invoice", "estimate", "credit_note", "payment", "journal", "generic"]
    fingerprint: str = Field(pattern=HEX64)
    payload_digest: str = Field(pattern=HEX64)
    task_id: UUID | None = None
    reason: str = Field(min_length=1, max_length=300)
    ttl_seconds: int = Field(default=3600, ge=60, le=86400)


@router.post("/business/overrides")
def hq_business_override(body: OverrideIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: biz.create_override(c, pp, tenant=body.tenant_id, kind=body.kind, fingerprint=body.fingerprint,
                                                      payload_digest=body.payload_digest, task_id=body.task_id, reason=body.reason,
                                                      ttl_seconds=body.ttl_seconds))


class FingerprintListIn(_M):
    tenant_id: str = Field(pattern=TENANT)
    limit: int = Field(default=50, ge=1, le=500)


@router.post("/business/fingerprints/list")
def hq_business_list(body: FingerprintListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return {"fingerprints": _run(p, lambda c, pp: biz.list_fingerprints(c, pp, tenant=body.tenant_id, limit=body.limit))}


# ── P2 Track C (item 9): authoritative usage meter and pre-call budget guard ──────────────────────────────────────────
PROVIDER = r"^[a-z][a-z0-9_.-]{1,31}$"
MODEL = r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,99}$"
TOKENS = Field(default=0, ge=0, lt=100_000_000)


class ModelEventIn(_Bound):
    agent_id: str = Field(pattern=AGENT)
    provider: str = Field(pattern=PROVIDER)
    model: str = Field(pattern=MODEL)
    input_tokens: int = TOKENS
    output_tokens: int = TOKENS
    cache_read_tokens: int = TOKENS
    cache_write_tokens: int = TOKENS
    request_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    ts: datetime
    reservation_id: UUID | None = None


@router.post("/usage/model-events")
def hq_usage_model_event(body: ModelEventIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: meter.record_model_event(
        c, pp, agent_id=body.agent_id, provider=body.provider, model=body.model, input_tokens=body.input_tokens,
        output_tokens=body.output_tokens, cache_read_tokens=body.cache_read_tokens, cache_write_tokens=body.cache_write_tokens,
        request_id=body.request_id, ts=body.ts, reservation_id=body.reservation_id, session_key=body.session_key))


class PrecheckIn(_M):
    agent_id: str = Field(pattern=AGENT)
    provider: str = Field(pattern=PROVIDER)
    model: str = Field(pattern=MODEL)
    est_input_tokens: int = TOKENS
    est_output_tokens: int = TOKENS             # the call's max_tokens: the estimate is then an upper bound
    est_cache_read_tokens: int = TOKENS
    est_cache_write_tokens: int = TOKENS


@router.post("/budget/precheck")
def hq_budget_precheck(body: PrecheckIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: meter.precheck(c, pp, agent_id=body.agent_id, provider=body.provider, model=body.model,
                                                 est_input_tokens=body.est_input_tokens, est_output_tokens=body.est_output_tokens,
                                                 est_cache_read_tokens=body.est_cache_read_tokens,
                                                 est_cache_write_tokens=body.est_cache_write_tokens))


class ReleaseIn(_M):
    reservation_id: UUID


@router.post("/budget/release")
def hq_budget_release(body: ReleaseIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: meter.release(c, pp, reservation_id=body.reservation_id))


class BudgetSettingsIn(_M):
    timezone: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_+/-]{0,63}$")
    reservation_ttl_seconds: int | None = Field(default=None, ge=30, le=3600)


@router.post("/budget/settings")
def hq_budget_settings(body: BudgetSettingsIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: meter.set_settings(c, pp, tz=body.timezone, reservation_ttl_seconds=body.reservation_ttl_seconds))


PRICE = Field(ge=0, lt=1_000_000, max_digits=14, decimal_places=6)


class PriceIn(_M):
    price_version: str = Field(pattern=r"^[a-z0-9][a-z0-9_.:-]{1,63}$")
    provider: str = Field(pattern=r"^(\*|[a-z][a-z0-9_.-]{1,31})$")
    model: str = Field(pattern=r"^(\*|[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,99})$")
    input_per_mtok: Decimal = PRICE
    output_per_mtok: Decimal = PRICE
    cache_read_per_mtok: Decimal = PRICE
    cache_write_per_mtok: Decimal = PRICE
    simulation: bool
    effective_from: datetime | None = None


@router.post("/usage/prices")
def hq_usage_price_add(body: PriceIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: meter.add_price(c, pp, price_version=body.price_version, provider=body.provider, model=body.model,
                                                  input_per_mtok=body.input_per_mtok, output_per_mtok=body.output_per_mtok,
                                                  cache_read_per_mtok=body.cache_read_per_mtok,
                                                  cache_write_per_mtok=body.cache_write_per_mtok, simulation=body.simulation,
                                                  effective_from=body.effective_from))


@router.post("/usage/prices/list")
def hq_usage_price_list(p: Principal = Depends(require_hq_principal)) -> dict:
    return {"prices": _run(p, meter.list_prices)}


class UsageSummaryIn(_M):
    agent_id: str | None = Field(default=None, pattern=AGENT)


@router.post("/usage/summary")
def hq_usage_summary(body: UsageSummaryIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: meter.summary(c, pp, agent_id=body.agent_id))


# ── P2 Track C (item 8): temporary egress domain grants for safe external search ──────────────────────────────────────
DOMAIN_IN = Field(min_length=4, max_length=253)


class EgressRequestIn(_Bound):
    agent_id: str = Field(pattern=AGENT)
    domain: str = DOMAIN_IN
    include_subdomains: bool = False
    reason: str = Field(min_length=1, max_length=300)
    ttl_seconds: int = Field(default=egress_mod.TTL_DEFAULT, ge=60, le=egress_mod.TTL_MAX)
    tenant_id: str | None = Field(default=None, pattern=TENANT)   # owner only (an agent's task comes from its live binding)
    task_id: UUID | None = None


@router.post("/egress/grants/request")
def hq_egress_request(body: EgressRequestIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        if pp.is_owner:
            tenant, task = body.tenant_id, (str(body.task_id) if body.task_id else None)
        elif body.session_key is not None:      # a task-scoped request: tenant / task from the agent's LIVE binding
            s = _scope(c, pp, body, need_tenant=False)
            tenant, task = s.tenant, s.task_id
        else:
            if body.tenant_id is not None or body.task_id is not None:
                raise store.HQError(403, "session_binding_required", tenant=body.tenant_id)
            tenant = task = None
        return egress_mod.request_grant(c, pp, agent_id=body.agent_id, domain=body.domain,
                                        include_subdomains=body.include_subdomains, reason=body.reason, tenant=tenant,
                                        task_id=task, ttl_seconds=body.ttl_seconds)
    return _run(p, run)


class EgressDecideIn(_M):
    grant_id: UUID
    decision: Literal["approve", "deny"]
    ttl_seconds: int | None = Field(default=None, ge=60, le=egress_mod.TTL_MAX)


@router.post("/egress/grants/decide")
def hq_egress_decide(body: EgressDecideIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: egress_mod.decide_grant(c, pp, grant_id=body.grant_id, decision=body.decision,
                                                          ttl_seconds=body.ttl_seconds))


class EgressRevokeIn(_M):
    grant_id: UUID


@router.post("/egress/grants/revoke")
def hq_egress_revoke(body: EgressRevokeIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: egress_mod.revoke_grant(c, pp, grant_id=body.grant_id))


class EgressListIn(_M):
    agent_id: str | None = Field(default=None, pattern=AGENT)
    active_only: bool = False


@router.post("/egress/grants/list")
def hq_egress_list(body: EgressListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return {"grants": _run(p, lambda c, pp: egress_mod.list_grants(c, pp, agent_id=body.agent_id, active_only=body.active_only))}


class EgressCheckIn(_Bound):
    agent_id: str = Field(pattern=AGENT)
    domain: str = DOMAIN_IN


@router.post("/egress/grants/check")
def hq_egress_check(body: EgressCheckIn, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        tenant = task = None
        if body.session_key is not None and not pp.is_owner:
            s = _scope(c, pp, body, need_tenant=False)
            tenant, task = s.tenant, s.task_id
        return egress_mod.check(c, pp, agent_id=body.agent_id, domain=body.domain, tenant=tenant, task_id=task)
    return _run(p, run)


class SearchConsumeIn(_M):
    agent_id: str = Field(pattern=AGENT)
    query_chars: int = Field(ge=1, le=2000)


@router.post("/egress/search/consume")
def hq_search_consume(body: SearchConsumeIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: egress_mod.search_consume(c, pp, agent_id=body.agent_id, query_chars=body.query_chars))


class EgressCategoryIn(_M):
    category: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,31}$")
    description: str = Field(min_length=1, max_length=200)
    domains: list[str] = Field(max_length=200)
    agents: list[str] = Field(max_length=20)


@router.post("/egress/categories")
def hq_egress_category(body: EgressCategoryIn, p: Principal = Depends(require_hq_principal)) -> dict:
    if not all(re.fullmatch(AGENT, a) for a in body.agents):
        raise HTTPException(status_code=422, detail={"code": "bad_agent"})
    return _run(p, lambda c, pp: egress_mod.set_category(c, pp, category=body.category, description=body.description,
                                                          domains=body.domains, agents=body.agents))


# ── P2 Track C (item 7 support): owner-only knowledge seed import with a leak check ───────────────────────────────────
class SeedRecordIn(_M):
    seed_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_.:-]{1,99}$")
    version: int = Field(ge=1, le=1_000_000)
    scope_kind: Literal["global", "tenant"]
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    domain: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,40}$")
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=20000)
    source: str = Field(min_length=1, max_length=300)
    confidence: Literal["low", "medium", "high"]
    sensitivity: Literal["public", "internal", "confidential", "restricted"]


class KnowledgeImportIn(_M):
    label: str = Field(min_length=1, max_length=120)
    records: list[SeedRecordIn] = Field(min_length=1, max_length=kimport.MAX_RECORDS)


@router.post("/knowledge/import")
def hq_knowledge_import(body: KnowledgeImportIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: kimport.import_records(c, pp, label=body.label, records=[r.model_dump() for r in body.records]))


class LeakMarkerIn(_M):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    kind: Literal["canary", "identifier"]
    value: str = Field(min_length=4, max_length=200)


@router.post("/knowledge/leak-markers")
def hq_knowledge_leak_marker(body: LeakMarkerIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: kimport.add_marker(c, pp, tenant=body.tenant_id, kind=body.kind, value=body.value))


# ── Phase 3: quota sentinel (DEC-29 / DEC-24 / DEC-30; HQ track 0008) ────────────────────────────────────────────────────
POOL = r"^P[1-9]$"


class QuotaSignalIn(_M):
    agent_id: str = Field(pattern=AGENT)
    kind: Literal["error", "probe_ok", "probe_fail"]
    provider: str | None = Field(default=None, pattern=PROVIDER)
    pool_id: str | None = Field(default=None, pattern=POOL)
    run_kind: Literal["interactive", "task", "background"] | None = None
    excerpt: str | None = Field(default=None, max_length=quota_mod.EXCERPT_MAX)


@router.post("/quota/signal")
def hq_quota_signal(body: QuotaSignalIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: quota_mod.signal(c, pp, agent_id=body.agent_id, kind=body.kind, provider=body.provider,
                                                   run_kind=body.run_kind, excerpt=body.excerpt, pool_id=body.pool_id))


class QuotaRouteIn(_M):
    agent_id: str = Field(pattern=AGENT)
    run_kind: Literal["interactive", "task", "background", "dev"]


@router.post("/quota/route")
def hq_quota_route(body: QuotaRouteIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: quota_mod.route(c, pp, agent_id=body.agent_id, run_kind=body.run_kind))


@router.post("/quota/state")
def hq_quota_state(p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: quota_mod.state(c, pp))


@router.post("/quota/dev-status")
def hq_quota_dev_status(p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: quota_mod.dev_status(c, pp))


class QuotaDevReportIn(_M):
    pool_id: str = Field(pattern=POOL)
    tokens: int = Field(ge=0, le=100_000_000)


@router.post("/quota/dev-report")
def hq_quota_dev_report(body: QuotaDevReportIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: quota_mod.dev_report(c, pp, pool_id=body.pool_id, tokens=body.tokens))


class QuotaPoolRef(_M):
    pool_id: str = Field(pattern=POOL)


@router.post("/quota/owner-reset")
def hq_quota_owner_reset(body: QuotaPoolRef, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: quota_mod.owner_reset(c, pp, pool_id=body.pool_id))


class QuotaSettingsIn(_M):
    warn_pct: int | None = Field(default=None, ge=10, le=95)
    throttle_pct: int | None = Field(default=None, ge=20, le=98)
    critical_pct: int | None = Field(default=None, ge=30, le=99)
    dev_share_p1_pct: int | None = Field(default=None, ge=0, le=100)
    dev_share_p2_pct: int | None = Field(default=None, ge=0, le=100)
    default_reset_seconds: int | None = Field(default=None, ge=60, le=2_592_000)


class QuotaPoolCfgIn(_M):
    allowed: bool | None = None
    capacity_tokens: int | None = Field(default=None, ge=1, le=10_000_000_000)
    window_seconds: int | None = Field(default=None, ge=600, le=2_592_000)
    providers: list[str] | None = Field(default=None, min_length=1, max_length=16)


class QuotaClassIn(_M):
    class_: Literal["C0", "C1", "C2", "C3", "C4"] = Field(alias="class")
    pools: list[str] = Field(min_length=1, max_length=4)


class QuotaConfigureIn(_M):
    settings: QuotaSettingsIn | None = None
    pools: dict[str, QuotaPoolCfgIn] | None = None
    classes: dict[str, QuotaClassIn] | None = None


@router.post("/quota/configure")
def hq_quota_configure(body: QuotaConfigureIn, p: Principal = Depends(require_hq_principal)) -> dict:
    settings = body.settings.model_dump(exclude_none=True) if body.settings else None
    pools = {k: v.model_dump(exclude_none=True) for k, v in (body.pools or {}).items()}
    for k in pools:
        if not re.fullmatch(POOL, k):
            raise HTTPException(status_code=422, detail={"code": "quota_pool_invalid"})
    for v in body.pools.values() if body.pools else []:
        if v.providers and not all(re.fullmatch(PROVIDER, x) for x in v.providers):
            raise HTTPException(status_code=422, detail={"code": "provider_invalid"})
    classes = {k: {"class": v.class_, "pools": v.pools} for k, v in (body.classes or {}).items()}
    for k, v in classes.items():
        if not re.fullmatch(AGENT, k) or not all(re.fullmatch(POOL, x) for x in v["pools"]):
            raise HTTPException(status_code=422, detail={"code": "quota_class_invalid"})
    return _run(p, lambda c, pp: quota_mod.configure(c, pp, settings=settings, pools=pools, classes=classes))


# ── Phase 3: organisational status board ───────────────────────────────────────────────────────────────────────────────
@router.post("/org/status")
def hq_org_status(p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: org_mod.status(c, pp))


# ── Phase 3: delegation, dispatcher, reports (HQ track 0010) ───────────────────────────────────────────────────────────
class DelegateIn(_M):
    tenant_id: str = Field(pattern=TENANT)
    title: str = Field(min_length=1, max_length=300)
    assignee: str = Field(pattern=AGENT)
    brief: str = Field(min_length=1, max_length=4000)
    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9_.:-]{8,128}$")
    parent_task_id: UUID | None = None
    kind: Literal["work", "audit_request"] = "work"


@router.post("/tasks/delegate")
def hq_task_delegate(body: DelegateIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: dispatch_mod.delegate(c, pp, tenant=body.tenant_id, title=body.title, assignee=body.assignee,
                                                        brief=body.brief, idempotency_key=body.idempotency_key,
                                                        parent_task_id=body.parent_task_id, kind=body.kind))


class TopLevelCapsIn(_M):
    scope: str = Field(pattern=r"^(\*|[a-z][a-z0-9-]{1,47})$")      # a tenant id, or "*" for every tenant without a row of its own
    open_max: int = Field(ge=0, le=1000)                             # 0 = revoked
    per_hour: int = Field(ge=0, le=1000)                             # 0 = revoked


@router.post("/tasks/top-level-caps")
def hq_top_level_caps_set(body: TopLevelCapsIn, p: Principal = Depends(require_hq_principal)) -> dict:
    """OWNER only (round 5, owner decision 1): caps on the top-level (main-rooted) tasks BASHT creates per tenant."""
    return _run(p, lambda c, pp: store.set_top_level_caps(c, pp, scope=body.scope, open_max=body.open_max, per_hour=body.per_hour))


class TopLevelCapsListIn(_M):
    pass


@router.post("/tasks/top-level-caps/list")
def hq_top_level_caps_list(body: TopLevelCapsListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, store.list_top_level_caps)


class DispatchIn(_M):
    limit: int = Field(default=20, ge=1, le=100)


@router.post("/tasks/dispatch")
def hq_task_dispatch(body: DispatchIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: dispatch_mod.dispatch_pending(c, pp, limit=body.limit))


class ReportIn(TaskRef):
    summary: str = Field(min_length=1, max_length=8000)
    artifacts: list[str] = Field(default_factory=list, max_length=20)
    outcome: Literal["completed", "partial", "blocked", "needs_owner"]


@router.post("/tasks/report")
def hq_task_report(body: ReportIn, p: Principal = Depends(require_hq_principal)) -> dict:
    if any(len(a) > 300 for a in body.artifacts):
        raise HTTPException(status_code=422, detail={"code": "artifact_ref_too_long"})

    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body, need_task=True)                    # the assignee's BOUND session decides tenant and task
        return dispatch_mod.submit_report(c, pp, tenant=s.tenant, task_id=s.task_uuid, summary=body.summary,
                                          artifacts=body.artifacts, outcome=body.outcome)
    return _run(p, run)


@router.post("/tasks/reports")
def hq_task_reports(body: TaskRef, p: Principal = Depends(require_hq_principal)) -> dict:
    def run(c: psycopg.Connection, pp: Principal) -> list[dict]:
        s = _scope(c, pp, body, need_task=True)
        return dispatch_mod.list_reports(c, pp, tenant=s.tenant, task_id=s.task_uuid)
    return {"reports": _run(p, run)}


# ── Phase 4: visual identity asset registry (track V2, HQ track 0011) ───────────────────────────────────────────────────
class VisualProposeIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{1,63}$")
    kind: Literal["logo", "wordmark", "icon", "palette", "typography", "template", "pattern", "photo", "other"]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    media_type: str = Field(pattern=r"^(image|application|font)/[a-z0-9.+-]{1,60}$")
    storage_ref: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,255}$")
    protected_regions: list[dict] = Field(default_factory=list, max_length=20)
    rules: dict = Field(default_factory=dict)


@router.post("/visual-assets/propose")
def hq_visual_asset_propose(body: VisualProposeIn, p: Principal = Depends(require_hq_principal)) -> dict:
    if ".." in body.storage_ref.split("/") or len(json.dumps(body.rules)) > 6000:
        raise HTTPException(status_code=422, detail={"code": "visual_asset_invalid"})
    def run(c: psycopg.Connection, pp: Principal) -> dict:
        s = _scope(c, pp, body)                                    # a specialist proposes from its bound task session
        return visual_mod.propose(c, pp, tenant=s.tenant, name=body.name, kind=body.kind, sha256=body.sha256,
                                  media_type=body.media_type, storage_ref=body.storage_ref,
                                  protected_regions=body.protected_regions, rules=body.rules)
    return _run(p, run)


class VisualDecideIn(_M):
    tenant_id: str = Field(pattern=TENANT)
    asset_id: UUID
    decision: Literal["approve", "reject", "retire"]
    note: str | None = Field(default=None, max_length=200)


@router.post("/visual-assets/decide")
def hq_visual_asset_decide(body: VisualDecideIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: visual_mod.decide(c, pp, tenant=body.tenant_id, asset_id=body.asset_id, decision=body.decision,
                                                    note=body.note))


class VisualListIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    status: Literal["proposed", "approved", "retired", "rejected"] | None = None


@router.post("/visual-assets/list")
def hq_visual_asset_list(body: VisualListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return {"assets": _run(p, lambda c, pp: visual_mod.list_assets(c, pp, tenant=_scope(c, pp, body).tenant, status=body.status))}


class VisualGateIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)


@router.post("/visual-assets/gate")
def hq_visual_asset_gate(body: VisualGateIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return {"assets": _run(p, lambda c, pp: visual_mod.gate_set(c, pp, tenant=_scope(c, pp, body).tenant))}


# ── CP tools (HQ tracks 0013 / 0014): grant requests, artifacts, notes, oversight read-only cross-tenant access ───────────────────
# docs/hq/CP_TOOLS_DESIGN.md. The write routes below take NO tenant / task field: both come from the caller's live session binding.
IDEMPOTENCY = r"^[A-Za-z0-9_.:-]{8,128}$"
TenantId = Annotated[str, Field(pattern=TENANT)]
EventClass = Literal["task", "grant", "grant_request", "approval", "effect", "egress", "knowledge", "session", "budget", "business",
                     "broker", "refused", "oversight", "artifact", "note", "visual_asset"]


class GrantRequestIn(_Bound):
    operations: list[str] = Field(min_length=1, max_length=8)
    reason: str = Field(min_length=1, max_length=1000)
    ttl_seconds: int = Field(default=cp_tools_mod.GRANT_REQUEST_TTL_DEFAULT, ge=60, le=cp_tools_mod.GRANT_REQUEST_TTL_MAX)
    idempotency_key: str = Field(pattern=IDEMPOTENCY)


@router.post("/grants/requests")
def hq_grant_request(body: GrantRequestIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: cp_tools_mod.request_grant(c, pp, session_key=body.session_key, operations=body.operations,
                                                            reason=body.reason, ttl_seconds=body.ttl_seconds,
                                                            idempotency_key=body.idempotency_key))


class GrantRequestListIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    status: Literal["pending", "approved", "denied", "expired"] | None = None
    agent_id: str | None = Field(default=None, pattern=AGENT)
    request_id: UUID | None = None
    limit: int = Field(default=50, ge=1, le=100)


@router.post("/grants/requests/list")
def hq_grant_request_list(body: GrantRequestListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return {"requests": _run(p, lambda c, pp: cp_tools_mod.list_requests(
        c, pp, session_key=body.session_key, tenant=body.tenant_id, status=body.status, agent_id=body.agent_id,
        request_id=body.request_id, limit=body.limit))}


class GrantRequestDecideIn(_M):
    request_id: UUID
    decision: Literal["approve", "deny"]
    operations: list[str] | None = Field(default=None, min_length=1, max_length=8)    # approve only: a SUBSET of what was asked
    ttl_seconds: int | None = Field(default=None, ge=60, le=cp_tools_mod.GRANT_REQUEST_TTL_MAX)   # approve only: at most what was asked
    note: str | None = Field(default=None, max_length=1000)
    caps: dict[str, int | float] | None = Field(default=None, max_length=8)     # approve only; default = the vocabulary's caps per operation


@router.post("/grants/requests/decide")
def hq_grant_request_decide(body: GrantRequestDecideIn, p: Principal = Depends(require_hq_principal)) -> dict:
    if body.decision == "deny" and (body.operations is not None or body.ttl_seconds is not None or body.caps is not None):
        raise HTTPException(status_code=422, detail={"code": "deny_takes_no_grant_terms"})
    return _run(p, lambda c, pp: cp_tools_mod.decide_request(c, pp, request_id=body.request_id, decision=body.decision,
                                                             operations=body.operations, ttl_seconds=body.ttl_seconds, note=body.note,
                                                             caps=body.caps))


class ArtifactPutIn(_Bound):
    filename: str = Field(min_length=1, max_length=120)
    media_type: str = Field(min_length=1, max_length=60)
    content: str = Field(min_length=1, max_length=1_000_000)     # the byte cap (256 KiB) is checked in cp_tools: 413 content_too_large
    idempotency_key: str = Field(pattern=IDEMPOTENCY)
    share_task_id: UUID | None = None      # round 5: explicit share with the subtree of the own task or an ancestor (default: isolated)


@router.post("/artifacts/put")
def hq_artifact_put(body: ArtifactPutIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: cp_tools_mod.put_artifact(c, pp, session_key=body.session_key, filename=body.filename,
                                                           media_type=body.media_type, content=body.content,
                                                           idempotency_key=body.idempotency_key, share_task_id=body.share_task_id))


class ArtifactGetIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)      # owner: required; an agent: must equal its binding if sent
    task_id: UUID | None = None
    filename: str = Field(min_length=1, max_length=120)
    version: int | None = Field(default=None, ge=1, le=100)


@router.post("/artifacts/get")
def hq_artifact_get(body: ArtifactGetIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: cp_tools_mod.get_artifact(c, pp, session_key=body.session_key, tenant=body.tenant_id,
                                                           task_id=body.task_id, filename=body.filename, version=body.version))


class ArtifactListIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)
    task_id: UUID | None = None
    all_versions: bool = False


@router.post("/artifacts/list")
def hq_artifact_list(body: ArtifactListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return {"artifacts": _run(p, lambda c, pp: cp_tools_mod.list_artifacts(c, pp, session_key=body.session_key, tenant=body.tenant_id,
                                                                           task_id=body.task_id, all_versions=body.all_versions))}


class NotePutIn(_Bound):
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=200_000)       # the byte cap (16 KiB) is checked in cp_tools: 413 content_too_large
    idempotency_key: str = Field(pattern=IDEMPOTENCY)
    share_task_id: UUID | None = None      # round 5: explicit share with the subtree of the own task or an ancestor (default: isolated)


@router.post("/notes/put")
def hq_note_put(body: NotePutIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: cp_tools_mod.put_note(c, pp, session_key=body.session_key, title=body.title, content=body.content,
                                                       idempotency_key=body.idempotency_key, share_task_id=body.share_task_id))


class NoteListIn(_Bound):
    tenant_id: str | None = Field(default=None, pattern=TENANT)      # owner: required; an agent: must equal its binding if sent
    task_id: UUID | None = None                                      # owner filter only
    task_only: bool = False                                          # an agent: only the notes of the bound task
    gateway: Literal["TD-A", "TD-B"] | None = None                   # owner filter only
    before_id: int | None = Field(default=None, ge=1)
    limit: int = Field(default=20, ge=1, le=50)


@router.post("/notes/list")
def hq_note_list(body: NoteListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    return _run(p, lambda c, pp: cp_tools_mod.list_notes(c, pp, session_key=body.session_key, tenant=body.tenant_id, task_id=body.task_id,
                                                         task_only=body.task_only, gateway=body.gateway, before_id=body.before_id,
                                                         limit=body.limit))


def _audit_td_a_attempt(request: Request, principal: Principal = Depends(require_hq_principal)) -> None:
    """Declared BEFORE `_no_td_a` on the oversight-read routes: a TD-A agent calling them is refused by `_no_td_a`, but that refusal
    happens before `_run`, so it would leave no evidence. This writes the `refused.<route>` audit row first (best effort; the 403
    is raised either way). `require_hq_principal` is cached per request: the signature and nonce are verified once."""
    if principal.kind != "agent" or principal.gateway != "TD-A":
        return
    endpoint = getattr(request.scope.get("endpoint"), "__name__", "call").removeprefix("hq_")
    try:
        conn = connect_runtime(get_settings().database_url, production=get_settings().is_production, application_name="safwan-hq")
    except DatabaseUnavailable:
        return
    try:
        _audit_refusal(conn, principal, endpoint, "oversight_endpoint_forbidden", None, None)
    finally:
        conn.close()


class OversightReadGrantIn(_M):
    grantee: Literal["miyar", "haseen"]
    tenant_ids: list[TenantId] = Field(min_length=1, max_length=10)
    event_classes: list[EventClass] = Field(min_length=1, max_length=20)
    allow_detail: bool = False
    window_from: datetime
    window_to: datetime
    max_rows: int = Field(default=50, ge=1, le=oversight_read_mod.MAX_ROWS)                 # per call
    max_total_rows: int = Field(default=1000, ge=1, le=oversight_read_mod.MAX_TOTAL_ROWS)    # over the grant's whole life
    max_calls: int = Field(default=50, ge=1, le=oversight_read_mod.MAX_CALLS)                # reads over the grant's whole life
    ttl_seconds: int = Field(ge=60, le=oversight_read_mod.GRANT_TTL_MAX)
    reason: str = Field(min_length=1, max_length=1000)


@router.post("/oversight/read-grants")
def hq_oversight_read_grant_create(body: OversightReadGrantIn, _audited: None = Depends(_audit_td_a_attempt), p: Principal = Depends(_no_td_a)) -> dict:
    return _run(p, lambda c, pp: oversight_read_mod.create_grant(
        c, pp, grantee=body.grantee, tenant_ids=body.tenant_ids, event_classes=list(body.event_classes), allow_detail=body.allow_detail,
        window_from=body.window_from, window_to=body.window_to, max_rows=body.max_rows, max_total_rows=body.max_total_rows,
        max_calls=body.max_calls, ttl_seconds=body.ttl_seconds, reason=body.reason))


class OversightReadGrantListIn(_Bound):         # an overseer sends its session key (live audit-task binding); the owner does not
    grantee: Literal["miyar", "haseen"] | None = None
    active_only: bool = False


@router.post("/oversight/read-grants/list")
def hq_oversight_read_grant_list(body: OversightReadGrantListIn, _audited: None = Depends(_audit_td_a_attempt), p: Principal = Depends(_no_td_a)) -> dict:
    return {"grants": _run(p, lambda c, pp: oversight_read_mod.list_grants(c, pp, grantee=body.grantee, active_only=body.active_only,
                                                                                          session_key=body.session_key))}


class OversightReadGrantRevokeIn(_M):
    grant_id: UUID
    reason: str = Field(min_length=1, max_length=1000)


@router.post("/oversight/read-grants/revoke")
def hq_oversight_read_grant_revoke(body: OversightReadGrantRevokeIn, _audited: None = Depends(_audit_td_a_attempt), p: Principal = Depends(_no_td_a)) -> dict:
    return _run(p, lambda c, pp: oversight_read_mod.revoke_grant(c, pp, grant_id=body.grant_id, reason=body.reason))


class OversightReadIn(_Bound):                  # session_key: the overseer's LIVE binding to an audit task (owner decision 2026-12-02)
    grant_id: UUID
    tenant_ids: list[TenantId] | None = Field(default=None, min_length=1, max_length=10)     # a subset of the grant's; omitted = all of them
    event_classes: list[EventClass] | None = Field(default=None, min_length=1, max_length=20)
    limit: int | None = Field(default=None, ge=1, le=oversight_read_mod.MAX_ROWS)           # never above the grant's own cap
    before_seq: int | None = Field(default=None, ge=1, lt=2**62)                              # pagination: older than this seq
    include_detail: bool = False                                                              # only when the grant allows `detail`


@router.post("/audit/oversight-read")
def hq_oversight_read(body: OversightReadIn, _audited: None = Depends(_audit_td_a_attempt), p: Principal = Depends(_no_td_a)) -> dict:
    # TD-A: refused by _no_td_a after _audit_td_a_attempt wrote the evidence; the owner (no gateway) is refused inside _run (audited)
    return _run(p, lambda c, pp: oversight_read_mod.read(c, pp, session_key=body.session_key, grant_id=body.grant_id, tenant_ids=body.tenant_ids,
                                                         event_classes=list(body.event_classes) if body.event_classes else None,
                                                         limit=body.limit, before_seq=body.before_seq, include_detail=body.include_detail))


class DlpRefusalListIn(_M):
    agent_id: str | None = Field(default=None, pattern=AGENT)
    kind: Literal["secret", "leak", "hidden"] | None = None
    limit: int = Field(default=100, ge=1, le=500)


@router.post("/dlp/refusals/list")
def hq_dlp_refusal_list(body: DlpRefusalListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    """OWNER only: which scan refused what, for whom (the agents themselves only ever see `content_refused`)."""
    return {"refusals": _run(p, lambda c, pp: cp_tools_mod.list_dlp_refusals(c, pp, agent_id=body.agent_id, kind=body.kind, limit=body.limit))}


class VocabularyListIn(_M):
    """No fields (body `{}`); extra="forbid" like every other route: an unknown field is a 422."""


@router.post("/grants/vocabulary/list")
def hq_grant_vocabulary_list(body: VocabularyListIn, p: Principal = Depends(require_hq_principal)) -> dict:
    """The operations an agent may ask for, with `caps_enforced` / `enabled` (only enabled ones can be requested or approved)."""
    return {"operations": _run(p, lambda c, pp: cp_tools_mod.list_vocabulary(c, pp))}
