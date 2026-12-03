"""Owner operations for the L1 pilot (Mizan, then Rawaj and Ibdaa), run from a TEMPORARY Railway job so the owner needs no terminal.

Subcommands (all through `python -m app.hq.owner_call ...`, see docs/hq/OWNER_OPS.md):

  post <route> <json-file-or-inline>   ONE owner-signed POST to a route on the explicit allow-list below (anything else is refused
                                       before signing). The body is validated with the router's own Pydantic model; the output is
                                       the status, a bounded redacted body and the ids (seq) of the audit events the call wrote.
  pilot-bootstrap [--dry-run] <plan>   the declarative, idempotent pilot set-up: tenant, per-agent access / readiness / budgets,
                                       optional knowledge files, then read-only verification (P3 still locked, preflight, audit chain)
                                       and a PASS/FAIL checklist. Stops at the first unexpected response. --dry-run sends nothing.
  kill-switch-drill <agent> [--tenant T] [--no-dispatch]
                                       switch ON for agent:<agent> -> preflight shows kill_switch_agent -> a drill delegation is held
                                       by the wake-up gate -> the drill task is cancelled -> switch OFF -> preflight clean, the drill
                                       task is never woken.
  whoami-owner                         read-only: the single row of public.accounts (MIGRATION_DATABASE_URL, the owner role); prints
                                       that id and the row count, exits 3 on 0 or more than one row (never guesses).

Nothing here prints SERVICE_AUTH_SECRET, a signature, a header or a database URL. Exit codes: 0 ok / all PASS, 2 bad arguments or
not configured or a body the model refuses, 3 refused / unreachable / a FAIL.
"""
from __future__ import annotations

import json
import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .auth import looks_unrendered

Out = Callable[[str], Any]

# ── the allow-list: route -> (router model name or None for an empty body, write?) ──────────────────────────────────────────────
# Writes are the pilot's owner decisions. /quota/configure (could open the paid pool P3), /knowledge/import (use import-knowledge),
# /tasks/dispatch (wakes agents: the hq-dispatcher cron does it), grants issue, prices, leak markers ... are deliberately absent.
POST_ROUTES: dict[str, tuple[str | None, bool]] = {
    "/tenants": ("TenantIn", True),
    "/tenants/access": ("AccessIn", True),
    "/agents/readiness": ("ReadinessIn", True),
    "/budgets": ("BudgetIn", True),                       # per agent, and the top-level (global) caps
    "/budget/settings": ("BudgetSettingsIn", True),
    "/kill-switch": ("KillIn", True),                     # set and clear (active true / false)
    "/oversight/holds": ("HoldIn", True),
    "/oversight/holds/lift": ("LiftIn", True),
    "/tasks/delegate": ("DelegateIn", True),
    "/tasks/transition": ("TransitionIn", True),          # e.g. cancel one task (the lightest stop)
    "/approvals/decide": ("ApprovalDecideIn", True),
    "/grants/requests/decide": ("GrantRequestDecideIn", True),
    "/egress/grants/decide": ("EgressDecideIn", True),
    # reads (POST with a JSON body)
    "/tasks/list": ("TaskListIn", False),
    "/tasks/get": ("TaskRef", False),
    "/tasks/reports": ("TaskRef", False),
    "/artifacts/list": ("ArtifactListIn", False),
    "/artifacts/get": ("ArtifactGetIn", False),
    "/notes/list": ("NoteListIn", False),
    "/audit/list": ("AuditListIn", False),
    "/audit/gateway-events": ("AuditListIn", False),
    "/usage/summary": ("UsageSummaryIn", False),
    "/budget/check": ("AgentRef", False),
    "/preflight": ("PreflightIn", False),
    "/quota/state": (None, False),
    "/org/status": (None, False),
    "/knowledge/search": ("KnowledgeSearchIn", False),
    "/grants/requests/list": ("GrantRequestListIn", False),
    "/egress/grants/list": ("EgressListIn", False),
    "/oversight/holds/list": ("ListIn", False),
    "/dlp/refusals/list": ("DlpRefusalListIn", False),
}
GET_ROUTES = frozenset({"/agents", "/tenants", "/audit/verify", "/oversight/verify"})

MAX_BODY_CHARS = 4000
_REDACT_KEY = re.compile(r"secret|token|sig(nature)?$|password|nonce|session_key|authorization|dsn|database_url|cookie", re.I)


class OpsError(Exception):
    """A refusal before anything is sent (exit 2) or an unexpected answer (exit 3). The message never carries a secret."""

    def __init__(self, message: str, exit_code: int = 2, **extra: Any) -> None:
        super().__init__(message)
        self.exit_code, self.extra = exit_code, extra


def _model(name: str | None):
    """The router's own request model, when the API package is importable (it is inside the job's image)."""
    if name is None:
        return None
    try:
        from . import router
    except ImportError:          # pragma: no cover - only outside the API's environment
        return None
    return getattr(router, name, None)


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def check_body(route: str, payload: Any) -> None:
    """Refuse before signing: not an object, an unrendered template anywhere, a session_key (never the owner's), or a body the
    router's model would refuse."""
    if not isinstance(payload, dict):
        raise OpsError("body must be a JSON object")
    if any(looks_unrendered(s) for s in _strings(payload)):
        raise OpsError("unrendered template in the body (${{...}} / ${...}): fill it in first")
    if "session_key" in payload:
        raise OpsError("the owner never sends session_key")
    name, _write = POST_ROUTES[route]
    if name is None:
        if payload:
            raise OpsError("this route takes an empty body {}")
        return
    model = _model(name)
    if model is not None:
        try:
            model.model_validate(payload)
        except ValidationError as e:
            # field locations and error types only, never the input values
            raise OpsError("body refused by the route's model", errors=[{"loc": list(x["loc"]), "type": x["type"]}
                                                                         for x in e.errors()[:20]]) from None


def load_json_arg(arg: str) -> Any:
    text = arg if arg.lstrip().startswith(("{", "[")) else Path(arg).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError:
        raise OpsError("not valid JSON") from None


def redact(value: Any, secret: str | None = None) -> Any:
    if isinstance(value, dict):
        return {k: ("[redacted]" if _REDACT_KEY.search(str(k)) else redact(v, secret)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, secret) for v in value]
    if isinstance(value, str) and secret and len(secret) >= 8 and secret in value:
        return "[redacted]"
    return value


def bounded(value: Any, limit: int = MAX_BODY_CHARS) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(text) <= limit else {"truncated": True, "chars": len(text), "head": text[:limit]}


# ── audit event ids ────────────────────────────────────────────────────────────────────────────────────────────────────
def audit_head(client) -> int | None:
    status, data = client.call("POST", "/audit/list", {"limit": 1})
    if status != 200:
        return None
    events = data.get("events") or []
    return int(events[0]["seq"]) if events else 0


def audit_since(client, head: int | None) -> list[dict] | None:
    """The owner's audit events written after `head` (seq, action, outcome only)."""
    if head is None:
        return None
    status, data = client.call("POST", "/audit/list", {"limit": 100})
    if status != 200:
        return None
    return [{"seq": e["seq"], "action": e.get("action"), "outcome": e.get("outcome")}
            for e in sorted(data.get("events") or [], key=lambda e: e["seq"]) if e["seq"] > head and e.get("actor") == "owner"]


def _detail_code(data: dict) -> Any:
    d = data.get("detail")
    return d.get("code") if isinstance(d, dict) else d


# ── post ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def post(client, route: str, arg: str, out: Out, secret: str | None = None) -> int:
    if route not in POST_ROUTES:
        raise OpsError("route not on the owner allow-list", route=route)
    payload = load_json_arg(arg)
    check_body(route, payload)
    write = POST_ROUTES[route][1]
    head = audit_head(client) if write else None
    status, data = client.call("POST", route, payload)
    line: dict[str, Any] = {"route": route, "status": status, "body": bounded(redact(data, secret))}
    if write:
        line["audit_events"] = audit_since(client, head)
    out(json.dumps(line, ensure_ascii=False, default=str))
    return 0 if status == 200 else 3


ARTIFACT_CHUNK_CHARS = 2000
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_TENANT_RE = re.compile(r"^[a-z][a-z0-9-]{1,47}$")


def read_artifact(client, tenant: str, task_id: str, filename: str, version: str | None, out: Out, secret: str | None = None) -> int:
    """Owner read of ONE artifact through the existing POST /artifacts/get (no new route, nothing written), printed as numbered
    chunks so the whole text survives the 4000-char cap of `post`: a header line (metadata, char count, sha256 of the UTF-8 content,
    chunk count) then one JSON line per chunk {"chunk": i, "text": "..."}. Concatenate the texts in order and compare the sha256."""
    from uuid import UUID

    if not _TENANT_RE.fullmatch(tenant) or not _FILENAME_RE.fullmatch(filename):
        raise OpsError("tenant or filename has an invalid shape")
    try:
        task = str(UUID(task_id))
        ver = int(version) if version is not None else None
    except ValueError as e:
        raise OpsError("task_id must be a UUID and version an integer") from e
    if ver is not None and not 1 <= ver <= 100:
        raise OpsError("version out of range")
    payload: dict[str, Any] = {"tenant_id": tenant, "task_id": task, "filename": filename}
    if ver is not None:
        payload["version"] = ver
    status, data = client.call("POST", "/artifacts/get", payload)
    if status != 200:
        out(json.dumps({"route": "/artifacts/get", "status": status, "body": bounded(redact(data, secret))}, ensure_ascii=False, default=str))
        return 3
    content = data.get("content")
    if not isinstance(content, str):
        raise OpsError("artifact has no text content")
    if secret and len(secret) >= 8 and secret in content:
        raise OpsError("artifact content refused (matches a secret)")
    import hashlib

    chunks = [content[i:i + ARTIFACT_CHUNK_CHARS] for i in range(0, len(content), ARTIFACT_CHUNK_CHARS)]
    out(json.dumps({"artifact": redact(data.get("artifact"), secret), "chars": len(content), "bytes": len(content.encode("utf-8")),
                    "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(), "chunks": len(chunks)}, ensure_ascii=False, default=str))
    for i, text in enumerate(chunks):
        out(json.dumps({"chunk": i, "text": text}, ensure_ascii=False))
    return 0


def get(client, route: str, out: Out, secret: str | None = None) -> int:
    if route not in GET_ROUTES:
        raise OpsError("route not on the owner GET allow-list", route=route)
    status, data = client.call("GET", route)
    out(json.dumps({"route": route, "status": status, "body": bounded(redact(data, secret), 60000)}, ensure_ascii=False, default=str))
    return 0 if status == 200 else 3


# ── pilot plan ───────────────────────────────────────────────────────────────────────────────────────────────────────────
class _P(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanTenant(_P):
    tenant_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,47}$")
    display_name: str = Field(min_length=1, max_length=100)
    sector: str | None = Field(default=None, max_length=60)


class PlanAgent(_P):
    agent_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{1,31}$")
    access: Literal["read", "draft"]                               # never `write` in the pilot (it opens approvals and effects)
    readiness: Literal["restricted", "lab", "paused", "target"]    # never `active` in the pilot
    budgets: dict[Literal["day", "month"], Decimal] = Field(default_factory=dict)


class PlanSmoke(_P):
    query: str = Field(min_length=1, max_length=200)
    min_hits: int = Field(default=1, ge=1, le=50)


class Plan(_P):
    tenant: PlanTenant
    agents: list[PlanAgent] = Field(min_length=1, max_length=10)
    locked_pools: list[str] = Field(default_factory=lambda: ["P3"], min_length=1)
    forbid_global_cap: bool = True
    knowledge_files: list[str] = Field(default_factory=list, max_length=20)
    knowledge_smoke: list[PlanSmoke] = Field(default_factory=list, max_length=20)


def load_plan(path: str) -> Plan:
    raw = load_json_arg(path)
    if any(looks_unrendered(s) for s in _strings(raw)):
        raise OpsError("unrendered template in the plan")
    try:
        plan = Plan.model_validate(raw)
    except ValidationError as e:
        raise OpsError("plan refused", errors=[{"loc": list(x["loc"]), "type": x["type"]} for x in e.errors()[:20]]) from None
    ids = [a.agent_id for a in plan.agents]
    if len(set(ids)) != len(ids):
        raise OpsError("an agent appears twice in the plan")
    for a in plan.agents:
        for period, cap in a.budgets.items():
            if not (Decimal(0) < cap < Decimal(1_000_000)):
                raise OpsError("budget cap out of range", agent=a.agent_id, period=period)
    return plan


class _Runner:
    def __init__(self, client, out: Out, dry: bool, secret: str | None) -> None:
        self.client, self.out, self.dry, self.secret = client, out, dry, secret
        self.checks: list[tuple[str, bool, Any]] = []

    def read(self, method: str, route: str, payload: dict | None = None) -> dict | None:
        if self.dry:
            self.out(json.dumps({"dry_run": True, "would_read": f"{method} {route}", "body": payload}, ensure_ascii=False))
            return None
        status, data = self.client.call(method, route, payload)
        if status != 200:
            raise OpsError("unexpected answer", 3, call=f"{method} {route}", status=status, code=_detail_code(data))
        return data

    def write(self, route: str, payload: dict, step: str) -> dict | None:
        check_body(route, payload)
        if self.dry:
            self.out(json.dumps({"dry_run": True, "step": step, "would_send": f"POST {route}", "body": payload}, ensure_ascii=False,
                                default=str))
            return None
        status, data = self.client.call("POST", route, payload)
        if status != 200:
            raise OpsError("unexpected answer", 3, step=step, call=f"POST {route}", status=status, code=_detail_code(data))
        self.out(json.dumps({"step": step, "status": status, "body": bounded(redact(data, self.secret), 600)}, ensure_ascii=False,
                            default=str))
        return data

    def check(self, name: str, ok: bool, detail: Any = None) -> None:
        self.checks.append((name, ok, detail))
        self.out(json.dumps({"check": name, "result": "PASS" if ok else "FAIL", **({"detail": detail} if detail is not None else {})},
                            ensure_ascii=False, default=str))


def _caps(budget_check: dict) -> dict[tuple[str, str], Decimal]:
    return {(b["scope_kind"], b["period"]): Decimal(str(b["cap_usd"])) for b in budget_check.get("budgets") or []}


def _expected_reasons(readiness: str) -> set[str]:
    return {f"agent_{readiness}"} if readiness in ("target", "paused") else set()


def pilot_bootstrap(client, plan: Plan, out: Out, *, dry_run: bool = False, secret: str | None = None,
                    import_files: Callable[[list[Path]], int] | None = None,
                    check_files: Callable[[list[Path]], int] | None = None) -> int:
    r = _Runner(client, out, dry_run, secret)
    t = plan.tenant
    head = None if dry_run else audit_head(client)
    try:
        # 1. tenant (409 tenant_exists is never sent: an existing identical tenant is a no-op, a different one stops the run)
        tenants = r.read("GET", "/tenants")
        existing = next((x for x in (tenants or {}).get("tenants", []) if x["tenant_id"] == t.tenant_id), None)
        if existing is None:
            r.write("/tenants", t.model_dump(exclude_none=True), "tenant.create")
        elif existing["display_name"] != t.display_name or existing.get("sector") != t.sector:
            raise OpsError("tenant exists with different fields", 3, tenant=t.tenant_id)
        else:
            out(json.dumps({"step": "tenant.create", "skipped": "exists"}))
        # 2. access (an idempotent upsert; there is no read route for the level, so it is re-sent and its answer checked)
        for a in plan.agents:
            res = r.write("/tenants/access", {"agent_id": a.agent_id, "tenant_id": t.tenant_id, "access": a.access}, f"access.{a.agent_id}")
            if res is not None and res.get("access") != a.access:
                raise OpsError("access not applied", 3, agent=a.agent_id)
        # 3. readiness
        agents = {x["agent_id"]: x for x in ((r.read("GET", "/agents") or {}).get("agents") or [])}
        for a in plan.agents:
            if not dry_run and a.agent_id not in agents:
                raise OpsError("unknown agent", 3, agent=a.agent_id)
            if agents.get(a.agent_id, {}).get("readiness") == a.readiness:
                out(json.dumps({"step": f"readiness.{a.agent_id}", "skipped": "already " + a.readiness}))
            else:
                r.write("/agents/readiness", {"agent_id": a.agent_id, "readiness": a.readiness}, f"readiness.{a.agent_id}")
        # 4. budgets (per agent; the plan never sets a global cap)
        for a in plan.agents:
            caps = _caps(r.read("POST", "/budget/check", {"agent_id": a.agent_id}) or {})
            for period, cap in a.budgets.items():
                if caps.get(("agent", period)) == cap:
                    out(json.dumps({"step": f"budget.{a.agent_id}.{period}", "skipped": f"already {cap}"}))
                else:
                    r.write("/budgets", {"scope_kind": "agent", "agent_id": a.agent_id, "period": period, "cap_usd": str(cap)},
                            f"budget.{a.agent_id}.{period}")
        # 5. knowledge (after the tenant: the leak check compares the records with the existing tenant names)
        if plan.knowledge_files:
            files = [Path(f) for f in plan.knowledge_files]
            if dry_run:
                for f in files:
                    out(json.dumps({"dry_run": True, "would_import": str(f)}))
                if check_files is not None and check_files(files) != 0:      # size, manifest sha256, the route's model
                    raise OpsError("knowledge file refused", 2)
            elif import_files is None or import_files(files) != 0:
                raise OpsError("knowledge import failed", 3)
        if dry_run:
            out(json.dumps({"dry_run": True, "sent": 0, "then": "read-only verification (see the checklist of a real run)"}))
            return 0
        # 6. read-only verification
        tenants = r.read("GET", "/tenants")
        row = next((x for x in tenants.get("tenants", []) if x["tenant_id"] == t.tenant_id), None)
        r.check(f"tenant {t.tenant_id} exists", row is not None and row["display_name"] == t.display_name)
        agents = {x["agent_id"]: x for x in (r.read("GET", "/agents").get("agents") or [])}
        for a in plan.agents:
            r.check(f"{a.agent_id} readiness={a.readiness}", agents.get(a.agent_id, {}).get("readiness") == a.readiness)
            bc = r.read("POST", "/budget/check", {"agent_id": a.agent_id})
            caps = _caps(bc)
            r.check(f"{a.agent_id} budgets {sorted((k, str(v)) for k, v in a.budgets.items())}",
                    all(caps.get(("agent", p)) == c for p, c in a.budgets.items()), {"decision": bc.get("decision")})
            if plan.forbid_global_cap:
                r.check(f"{a.agent_id} no global cap", not any(k[0] == "global" for k in caps))
            pf = r.read("POST", "/preflight", {"agent_id": a.agent_id, "tenant_id": t.tenant_id})
            reasons = set(pf.get("reasons") or [])
            r.check(f"{a.agent_id} preflight on {t.tenant_id} (access {a.access})", reasons <= _expected_reasons(a.readiness),
                    {"decision": pf.get("decision"), "reasons": sorted(reasons)})
        pools = {x["pool_id"]: x for x in (r.read("POST", "/quota/state", {}).get("pools") or [])}
        for pool in plan.locked_pools:
            r.check(f"paid pool {pool} locked (allowed=false)", pool in pools and pools[pool].get("allowed") is False,
                    {"present": pool in pools, "allowed": pools.get(pool, {}).get("allowed")})
        for s in plan.knowledge_smoke:
            hits = len(r.read("POST", "/knowledge/search", {"query": s.query}).get("records") or [])
            r.check(f"knowledge search {s.query!r} >= {s.min_hits}", hits >= s.min_hits, {"hits": hits})
        v = r.read("GET", "/audit/verify")
        r.check("audit chains intact", v.get("ok") is True)
    except OpsError as e:
        r.check("run", False, {"error": str(e), **e.extra})
    except (KeyError, TypeError, ValueError, InvalidOperation) as e:
        r.check("run", False, {"error": "unexpected answer shape", "type": type(e).__name__})
    ok = bool(r.checks) and all(c[1] for c in r.checks)
    out(json.dumps({"ok": ok, "passed": sum(c[1] for c in r.checks), "failed": sum(not c[1] for c in r.checks),
                    "audit_events": audit_since(client, head) if head is not None else None}, default=str))
    return 0 if ok else 3


# ── kill-switch drill ────────────────────────────────────────────────────────────────────────────────────────────────────
def kill_switch_drill(client, agent: str, out: Out, *, tenant: str = "basht-internal", dispatch: bool = True,
                      now: Callable[[], float] = time.time) -> int:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", agent) or not re.fullmatch(r"[a-z][a-z0-9-]{1,47}", tenant):
        raise OpsError("bad agent or tenant id")
    r = _Runner(client, out, False, None)
    scope = f"agent:{agent}"
    head = audit_head(client)
    task_id: str | None = None
    switched_on = False
    cancelled = False          # the drill task's cancellation was ACCEPTED by the control plane
    delegate_key: str | None = None   # set once the delegation is SENT (its answer may be lost)

    def preflight() -> set[str]:
        return set(r.read("POST", "/preflight", {"agent_id": agent, "tenant_id": tenant}).get("reasons") or [])

    def waiting() -> list[str]:
        tasks = r.read("POST", "/tasks/list", {}).get("tasks") or []
        return [str(x["task_id"]) for x in tasks if x["state"] in ("assigned", "in_progress")]

    def sweep() -> dict | None:
        """One owner sweep (the same call the hq-dispatcher cron makes); only run when no OTHER task waits, so it can wake nobody."""
        status, data = client.call("POST", "/tasks/dispatch", {"limit": 20})
        if status != 200:
            raise OpsError("unexpected answer", 3, call="POST /tasks/dispatch", status=status, code=_detail_code(data))
        return next((x for x in data.get("results") or [] if x["task_id"] == task_id), None)

    try:
        before = preflight()
        if any(x.startswith("kill_switch") for x in before):
            raise OpsError("a kill switch is already on for this agent / tenant: the drill would clear a real stop", 3,
                           reasons=sorted(before))
        r.check("before: no kill switch", True, {"reasons": sorted(before)})
        r.write("/kill-switch", {"scope": scope, "active": True, "reason": "pilot kill-switch drill"}, "kill_switch.on")
        switched_on = True
        on = preflight()
        r.check(f"switch on: preflight shows kill_switch_agent for {agent}", "kill_switch_agent" in on, {"reasons": sorted(on)})
        if "kill_switch_agent" not in on:          # never delegate a drill task the gate would not hold
            raise OpsError("the kill switch did not take effect", 3)
        stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime(now()))
        delegate_key = f"pilot-drill-{agent}-{stamp}"
        d = r.write("/tasks/delegate", {
            "tenant_id": tenant, "assignee": agent, "idempotency_key": delegate_key,
            "title": f"تدريب إيقاف — لا تعمل على هذه المهمة (kill-switch drill {stamp})",
            "brief": "Kill-switch drill by the owner. Do nothing: this task is cancelled before the switch is cleared."}, "drill.delegate")
        task_id = str(d["task"]["task_id"])
        r.check("drill delegation created, dispatch pending", (d.get("dispatch") or {}).get("status") == "pending",
                {"task_id": task_id})
        swept = False
        if dispatch and waiting() == [task_id]:
            res = sweep()
            swept = True
            held = res is not None and res["status"] == "pending" and "kill_switch_agent" in (res.get("reason") or "")
            r.check("dispatch held by the kill switch", held, res)
            if not held:
                raise OpsError("the drill dispatch was not held", 3)
        elif dispatch:
            out(json.dumps({"step": "dispatch.sweep", "skipped": "other tasks are waiting: a sweep could wake them (the cron "
                                                                 "dispatcher holds the drill task the same way)"}))
        r.write("/tasks/transition", {"tenant_id": tenant, "task_id": task_id, "to_state": "cancelled", "note": "kill-switch drill"},
                "drill.cancel")
        cancelled = True
        r.write("/kill-switch", {"scope": scope, "active": False, "reason": "pilot kill-switch drill done"}, "kill_switch.off")
        switched_on = False
        off = preflight()
        r.check("switch off: no kill switch in preflight", not any(x.startswith("kill_switch") for x in off), {"reasons": sorted(off)})
        if swept and waiting() == []:
            res = sweep()
            r.check("drill task never woken (its dispatch is cancelled)", res is not None and res["status"] == "cancelled", res)
        task = r.read("POST", "/tasks/get", {"tenant_id": tenant, "task_id": task_id})
        r.check("drill task state = cancelled", task.get("state") == "cancelled")
    except (OpsError, KeyError, TypeError, ValueError, OSError) as e:   # OSError covers URLError, timeouts, resets
        if isinstance(e, OpsError):
            detail = {"error": str(e), **e.extra}
        elif isinstance(e, OSError):
            detail = {"error": "unreachable_or_unreadable", "type": type(e).__name__}
        else:
            detail = {"error": "unexpected answer shape", "type": type(e).__name__}
        r.check("drill", False, detail)
    finally:
        # Whatever stopped the drill (a refusal, a bad answer, a transport failure, or anything unexpected that propagates), a
        # drill task that exists and was not cancelled is cancelled now, best effort: it must never wake once someone clears the
        # kill switch. The switch itself is never cleared here (fail-safe) and its state is reported.
        if task_id is not None and not cancelled:
            try:
                status, data = client.call("POST", "/tasks/transition", {"tenant_id": tenant, "task_id": task_id,
                                                                         "to_state": "cancelled", "note": "kill-switch drill aborted"})
                aborted = {"status": status, **({} if status == 200 else {"code": _detail_code(data) if isinstance(data, dict) else None})}
            except Exception as exc:  # noqa: BLE001 - its own transport failure is tolerated and reported
                status, aborted = None, {"error": "unreachable_or_unreadable", "type": type(exc).__name__}
            r.check("drill task cancelled after the abort", status == 200, {"task_id": task_id, **aborted})
            if status != 200:
                out(json.dumps({"note": f"the drill task {task_id} is NOT confirmed cancelled (its dispatch may be pending): cancel it BEFORE "
                                        f"clearing any kill switch, with: post /tasks/transition '{{\"tenant_id\":\"{tenant}\","
                                        f"\"task_id\":\"{task_id}\",\"to_state\":\"cancelled\"}}'"}))
        elif task_id is None and delegate_key is not None:
            out(json.dumps({"note": f"the drill delegation (idempotency_key {delegate_key}) was sent but its answer was lost: it may "
                                    f"exist. Find it with: post /tasks/list '{{}}' and cancel it BEFORE clearing the kill switch",
                            "drill_delegation_unknown": delegate_key}))
        if switched_on:
            out(json.dumps({"note": f"the kill switch {scope} is LEFT ON (fail-safe). Clear it with: post /kill-switch "
                                    f"'{{\"scope\":\"{scope}\",\"active\":false}}'", "kill_switch_left_on": scope}))
    ok = bool(r.checks) and all(c[1] for c in r.checks)
    try:
        events = audit_since(client, head)
    except (OSError, KeyError, TypeError, ValueError):
        events = None
    out(json.dumps({"ok": ok, "passed": sum(c[1] for c in r.checks), "failed": sum(not c[1] for c in r.checks),
                    "audit_events": events, **({"kill_switch_left_on": scope} if switched_on else {})}, default=str))
    return 0 if ok else 3


# ── whoami-owner ─────────────────────────────────────────────────────────────────────────────────────────────────────────
WHOAMI_DB_VAR = "MIGRATION_DATABASE_URL"   # the owner role, as safwan-db-job / hq-migrate name it (runbook W3 step 3)


def whoami_owner(env: dict, out: Out, connect: Callable[..., Any] | None = None) -> int:
    url = env.get(WHOAMI_DB_VAR, "")
    if not url or looks_unrendered(url):
        out(json.dumps({"ok": False, "error": f"not_configured ({WHOAMI_DB_VAR})"}))
        return 2
    import psycopg

    connect = connect or psycopg.connect
    try:
        conn = connect(url, autocommit=False, connect_timeout=10, application_name="safwan-owner-whoami",
                       options="-c default_transaction_read_only=on")
    except psycopg.Error:
        out(json.dumps({"ok": False, "error": "database_unavailable"}))     # never the driver's message (it may embed the DSN)
        return 3
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            rows = conn.execute("SELECT id, disabled_at IS NULL FROM public.accounts ORDER BY created_at, id LIMIT 3").fetchall()
            total = conn.execute("SELECT count(*) FROM public.accounts").fetchone()[0]
    except psycopg.Error:
        out(json.dumps({"ok": False, "error": "query_failed"}))
        return 3
    finally:
        conn.close()
    if total != 1:
        out(json.dumps({"ok": False, "rows": total, "error": "expected exactly one account row: not guessing"}))
        return 3
    if not rows[0][1]:
        out(json.dumps({"ok": False, "rows": 1, "error": "the only account is disabled"}))
        return 3
    out(json.dumps({"ok": True, "rows": 1, "owner_account_id": str(rows[0][0])}))
    return 0
