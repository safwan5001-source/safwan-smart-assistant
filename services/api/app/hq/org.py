"""Phase 3, organisational operation: one live status board per agent (owner and BASHT; HQ schema as is, no migration).

  POST /org/status   owner: every agent; BASHT (`main`, the coordinator): every agent in the tenants it can read (RLS applies to
                     the task counts, so main never sees another tenant's work). Per agent: identity, trust domain, readiness,
                     priority class and pools, task counts by state (active / waiting on approval / escalated / blocked / done in
                     the last 7 days), its oldest active task, the last time it acted on a task, active oversight holds that
                     cover it, today's spend vs caps, and the quota pool levels. Plus the organisation's escalation queue (tasks
                     in `escalated`), the unacknowledged oversight alerts (owner only), and the kill switches.
It is read-only and makes no model call: what the owner (and the BASHT app) needs to see who is doing what, what is stuck,
what is waiting for the owner, and whether any agent is held, over budget or short of quota.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import psycopg

from .auth import Principal

ACTIVE = ("assigned", "in_progress", "awaiting_approval", "effect_pending", "effect_unknown", "review")


def _err(status: int, code: str, **extra: Any):
    from .store import HQError
    return HQError(status, code, **extra)


def status(conn: psycopg.Connection, p: Principal) -> dict:
    from .store import _all

    if not (p.is_owner or (p.is_gateway_agent and p.gateway == "TD-A" and p.agent_id == "main")):
        raise _err(403, "owner_or_coordinator_only")
    now = datetime.now(timezone.utc)
    agents = _all(conn, "SELECT a.agent_id, a.name_ar, a.name_en, a.role, a.trust_domain, a.readiness, a.autonomy_effective,"
                        " c.class, c.pools FROM hq.agents a LEFT JOIN hq.quota_agent_classes c USING (agent_id) ORDER BY a.agent_id")
    counts = _all(conn, "SELECT assignee AS agent_id, state, count(*) AS n, min(created_at) FILTER (WHERE state = ANY(%(a)s)) AS oldest,"
                        " max(updated_at) AS last_update FROM hq.tasks WHERE hq.agent_can_access(tenant_id, 'read') AND assignee IS NOT NULL"
                        " AND (state = ANY(%(a)s) OR state IN ('escalated', 'blocked', 'proposed', 'queued')"
                        "      OR (state = 'done' AND updated_at > now() - interval '7 days'))"
                        " GROUP BY assignee, state", {"a": list(ACTIVE)})
    holds = _all(conn, "SELECT h.hold_id, h.scope_kind, h.agent_id, h.tenant_id, h.task_id, h.source_agent, h.expires_at FROM hq.oversight_holds h"
                       " WHERE h.lifted_at IS NULL AND h.expires_at > now()") if p.is_owner else []
    esc = _all(conn, "SELECT tenant_id, task_id, title, assignee, updated_at FROM hq.tasks WHERE state = 'escalated'"
                     " AND hq.agent_can_access(tenant_id, 'read') ORDER BY updated_at LIMIT 50")
    alerts = _all(conn, "SELECT al.alert_id, al.kind, al.source_agent, al.severity, al.at FROM hq.oversight_alerts al"
                        " WHERE NOT EXISTS (SELECT 1 FROM hq.oversight_alert_acks k WHERE k.alert_id = al.alert_id)"
                        " ORDER BY al.seq DESC LIMIT 50") if p.is_owner else []
    kills = _all(conn, "SELECT scope, active, reason, at FROM hq.kill_switch WHERE active") if p.is_owner else []
    pools = {r["pool_id"]: r for r in _all(conn, "SELECT pool_id, state, exhausted_until, allowed FROM hq.quota_pools")}
    by_agent: dict[str, dict] = {}
    for c in counts:
        a = by_agent.setdefault(c["agent_id"], {"by_state": {}, "oldest_active": None, "last_update": None})
        a["by_state"][c["state"]] = int(c["n"])
        if c["oldest"] and (a["oldest_active"] is None or c["oldest"] < a["oldest_active"]):
            a["oldest_active"] = c["oldest"]
        if c["last_update"] and (a["last_update"] is None or c["last_update"] > a["last_update"]):
            a["last_update"] = c["last_update"]
    board = []
    for a in agents:
        t = by_agent.get(a["agent_id"], {"by_state": {}, "oldest_active": None, "last_update": None})
        st = t["by_state"]
        spend = _all(conn, "SELECT scope_kind, period, cap_usd, spent_usd, reserved_usd FROM hq.budget_ledger(%s)"
                           " WHERE scope_kind = 'agent'", (a["agent_id"],)) if p.is_owner else []
        agent_holds = [h for h in holds if h["agent_id"] == a["agent_id"] or h["scope_kind"] == "tenant"]
        active = sum(st.get(s, 0) for s in ACTIVE)
        flags = []
        if st.get("escalated"):
            flags.append("escalated_waiting_owner")
        if st.get("awaiting_approval"):
            flags.append("awaiting_approval")
        if st.get("effect_unknown"):
            flags.append("effect_unknown_needs_reconcile")
        if any(h["agent_id"] == a["agent_id"] for h in holds):
            flags.append("held_by_oversight")
        if a["pools"] and all(pools.get(x, {}).get("state") == "exhausted" for x in a["pools"]):
            flags.append("all_quota_pools_exhausted")
        if any(r["cap_usd"] is not None and r["spent_usd"] + r["reserved_usd"] >= r["cap_usd"] for r in spend):
            flags.append("budget_exhausted")
        board.append({**{k: a[k] for k in ("agent_id", "name_ar", "name_en", "role", "trust_domain", "readiness", "autonomy_effective")},
                      "class": a["class"], "pools": [{"pool_id": x, "state": pools.get(x, {}).get("state")} for x in (a["pools"] or [])],
                      "tasks": {"active": active, "by_state": st, "oldest_active": t["oldest_active"], "last_update": t["last_update"]},
                      "holds": len(agent_holds), "budget": spend, "flags": flags,
                      "operational": ("held" if "held_by_oversight" in flags else "blocked" if {"budget_exhausted", "all_quota_pools_exhausted"} & set(flags)
                                      else "busy" if active else "idle") if a["readiness"] in ("active", "restricted", "lab") else a["readiness"]})
    return {"at": now, "agents": board, "escalations": esc, "unacked_alerts": alerts, "kill_switches": kills,
            "viewer": "owner" if p.is_owner else "coordinator"}
