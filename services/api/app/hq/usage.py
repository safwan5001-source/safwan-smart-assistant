"""The authoritative usage meter and the pre-call budget guard (P2 Track C, item 9; HQ track 0006).

  POST /budget/precheck      gateway (TD-A / TD-B), before a model call: allow / deny + remaining, and a RESERVATION of the
                             estimated cost computed here from the price table. Under one advisory lock with every other
                             precheck and usage event, so concurrent calls cannot overshoot a cap. Hard deny when spent +
                             reserved >= cap, or when spent + reserved + estimate > cap (a call that fits exactly is allowed).
  POST /usage/model-events   gateway, after the call: the PROVIDER-REPORTED usage {agent_id, provider, model, input / output /
                             cache_read / cache_write tokens, request_id, ts}. Idempotent by (provider, request_id); the cost is
                             computed here (a client never sends one); settles the call's reservation (actual replaces estimate).
  POST /budget/release       gateway: the call never reached the provider -> its reservation stops counting.
An active reservation past its expiry counts as SPENT at its estimate (lapsed): leaving out the usage event never makes a call
free. Periods are calendar days / months in the budget time zone (hq.budget_settings, default Asia/Riyadh, DEC-19); every
instant is stored in UTC. Thresholds 50 / 80 / 100 % of a cap are audited once per period (`budget.threshold`; 80 and 100 notify
the owner), exactly like the existing /usage path.

Trust (stated precisely): the meter trusts the gateway's token counts (the provider reports them to the gateway, not to the
CP). With the single TD-A key, a process that can read it can under-report or skip TD-A events (R4 H2 residual, §7.6 of the
coordination doc); each event records the key scope that signed it ("domain" or "agent" with a per-agent sub-key, item 4).
The provider-side hard limits stay the last line (BUDGET-v2).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Any
from uuid import UUID

import psycopg

from .auth import Principal

BUDGET_LOCK = 72_620_246            # advisory-lock key: every precheck / model event / release serialises on it
MTOK = Decimal(1_000_000)
COST_QUANTUM = Decimal("1e-10")
ALERT_THRESHOLDS = (50, 80, 100)
TS_PAST = timedelta(days=7)
TS_FUTURE = timedelta(minutes=5)
PRECHECK_STOP_REASONS = ("kill_switch_global", "kill_switch_agent", "unknown_agent")
OVERSEERS = ("miyar", "haseen")


def _err(status: int, code: str, **extra: Any):
    from .store import HQError
    return HQError(status, code, **extra)


def _require_gateway(p: Principal, agent_id: str) -> None:
    if not p.is_gateway_agent:
        raise _err(403, "gateway_principals_only")
    if p.agent_id != agent_id:
        raise _err(403, "usage_of_another_agent")


def _lock(conn: psycopg.Connection) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (BUDGET_LOCK,))


def price(conn: psycopg.Connection, provider: str, model: str) -> dict:
    r = conn.execute("SELECT * FROM hq.model_price(%s, %s)", (provider, model)).fetchone()
    if r is None:
        raise _err(503, "price_table_empty")
    return {"price_id": r[0], "price_version": r[1], "is_default": r[2], "input": Decimal(r[3]), "output": Decimal(r[4]),
            "cache_read": Decimal(r[5]), "cache_write": Decimal(r[6]), "simulation": r[7]}


def cost_of(pr: dict, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> Decimal:
    """Exact decimal cost, rounded UP to 1e-10 USD (never under-counts)."""
    c = (Decimal(input_tokens) * pr["input"] + Decimal(output_tokens) * pr["output"] + Decimal(cache_read) * pr["cache_read"]
         + Decimal(cache_write) * pr["cache_write"]) / MTOK
    return c.quantize(COST_QUANTUM, rounding=ROUND_CEILING)


def ledger(conn: psycopg.Connection, agent_id: str) -> list[dict]:
    out = []
    for r in conn.execute("SELECT scope_kind, agent_id, period, cap_usd, spent_usd, reserved_usd, period_start"
                          " FROM hq.budget_ledger(%s)", (agent_id,)).fetchall():
        out.append({"scope_kind": r[0], "agent_id": r[1], "period": r[2], "cap": Decimal(r[3]), "spent": Decimal(r[4]),
                    "reserved": Decimal(r[5]), "period_start": r[6]})
    return out


def _pct(x: Decimal, cap: Decimal) -> Decimal:
    return (x / cap * 100) if cap > 0 else Decimal(100)


def _view(b: dict, extra: Decimal = Decimal(0)) -> dict:
    used = b["spent"] + b["reserved"] + extra
    return {"scope_kind": b["scope_kind"], "agent_id": b["agent_id"], "period": b["period"], "cap_usd": _s(b["cap"]),
            "spent_usd": _s(b["spent"]), "reserved_usd": _s(b["reserved"] + extra), "remaining_usd": _s(max(b["cap"] - used, Decimal(0))),
            "percent": str(_pct(used, b["cap"]).quantize(Decimal("0.01"))),
            "period_start": b["period_start"].astimezone(timezone.utc).isoformat()}


def _s(d: Decimal) -> str:
    d = d.normalize()
    return "0" if d == 0 else format(d, "f")


def _settings(conn: psycopg.Connection) -> tuple[str, int]:
    r = conn.execute("SELECT timezone, reservation_ttl_seconds FROM hq.budget_settings WHERE singleton").fetchone()
    return r[0], r[1]


def precheck(conn: psycopg.Connection, p: Principal, *, agent_id: str, provider: str, model: str, est_input_tokens: int,
             est_output_tokens: int, est_cache_read_tokens: int = 0, est_cache_write_tokens: int = 0) -> dict:
    from .store import audit, preflight_reasons

    _require_gateway(p, agent_id)
    _lock(conn)
    pr = price(conn, provider, model)
    est = cost_of(pr, est_input_tokens, est_output_tokens, est_cache_read_tokens, est_cache_write_tokens)
    stops = [r for r in preflight_reasons(conn, agent_id, None, None) if r in PRECHECK_STOP_REASONS]
    rows = ledger(conn, agent_id)
    reasons = list(stops)
    auditing = agent_id in OVERSEERS and conn.execute(
        "SELECT 1 FROM hq.tasks WHERE assignee = %s AND kind = 'audit_request' AND state IN ('assigned', 'in_progress') LIMIT 1",
        (agent_id,)).fetchone() is not None
    for b in rows:
        # P4 second review (M4): while an overseer works an audit_request assigned to it, other agents' spend of the shared (global) cap never
        # starves its model calls (the same rule as its wake-up in dispatch.py). Its OWN per-agent cap, holds and kill switches still apply,
        # its spend is still recorded, and outside an open audit the global cap applies to it like to everyone.
        if auditing and b["scope_kind"] == "global":
            continue
        used = b["spent"] + b["reserved"]
        if used >= b["cap"]:
            reasons.append(f"budget_exhausted:{b['scope_kind']}:{b['period']}")
        elif used + est > b["cap"]:
            reasons.append(f"budget_would_exceed:{b['scope_kind']}:{b['period']}")
    tz, ttl = _settings(conn)
    common = {"agent_id": agent_id, "estimated_cost_usd": _s(est), "price_version": pr["price_version"],
              "priced_by_default": pr["is_default"], "simulation_prices": pr["simulation"], "timezone": tz}
    if reasons:
        audit(conn, p, "budget.precheck", "deny", detail={"agent": agent_id, "reasons": reasons[:8], "estimate": _s(est)})
        return {"decision": "deny", "reasons": reasons, "reservation_id": None, "budgets": [_view(b) for b in rows], **common}
    r = conn.execute("INSERT INTO hq.budget_reservations (agent_id, gateway, provider, model, est_input_tokens, est_output_tokens,"
                     " est_cache_read_tokens, est_cache_write_tokens, est_cost_usd, price_id, expires_at)"
                     " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))"
                     " RETURNING reservation_id, expires_at",
                     (agent_id, p.gateway, provider, model, est_input_tokens, est_output_tokens, est_cache_read_tokens,
                      est_cache_write_tokens, est, pr["price_id"], float(ttl))).fetchone()
    views = [_view(b, est) for b in rows]
    level = max((t for v in views for t in ALERT_THRESHOLDS if Decimal(v["percent"]) >= t), default=0)
    return {"decision": "allow", "reasons": [], "reservation_id": str(r[0]),
            "expires_at": r[1].astimezone(timezone.utc).isoformat(), "alert_level": level, "budgets": views, **common}


def release(conn: psycopg.Connection, p: Principal, *, reservation_id: UUID) -> dict:
    if not p.is_gateway_agent:
        raise _err(403, "gateway_principals_only")
    _lock(conn)
    r = conn.execute("UPDATE hq.budget_reservations SET state = 'released', settled_at = now()"
                     " WHERE reservation_id = %s AND agent_id = %s AND state = 'active' RETURNING reservation_id",
                     (reservation_id, p.agent_id)).fetchone()
    if r is None:
        raise _err(409, "reservation_not_active")
    return {"reservation_id": str(reservation_id), "state": "released"}


def _crossings(before: list[dict], after: list[dict]) -> list[dict]:
    prev = {(b["scope_kind"], b["period"]): b for b in before}
    out = []
    for b in after:
        a = prev.get((b["scope_kind"], b["period"]))
        for t in ALERT_THRESHOLDS:
            if _pct(b["spent"], b["cap"]) >= t and not (a and _pct(a["spent"], a["cap"]) >= t):
                out.append({"scope_kind": b["scope_kind"], "period": b["period"], "threshold": t})
    return out


def record_model_event(conn: psycopg.Connection, p: Principal, *, agent_id: str, provider: str, model: str, input_tokens: int,
                       output_tokens: int, cache_read_tokens: int, cache_write_tokens: int, request_id: str, ts: datetime,
                       reservation_id: UUID | None, session_key: str | None) -> dict:
    from .store import _LIVE_BINDING, _one, audit, digest_of

    _require_gateway(p, agent_id)
    now = datetime.now(timezone.utc)
    ts_utc = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if not (now - TS_PAST <= ts_utc <= now + TS_FUTURE):
        raise _err(422, "usage_ts_out_of_range")
    tenant = task = binding = None
    if session_key is not None:   # attribution only: an expired binding never loses the usage, it is just unattributed
        b = _one(conn, _LIVE_BINDING + " AND b.session_key = hq.logical_hook_key(%(a)s, %(k)s)", {"a": agent_id, "k": session_key})
        if b is not None:
            tenant, task, binding = b["tenant_id"], b["task_id"], b["binding_id"]
    body_digest = digest_of({"agent": agent_id, "provider": provider, "model": model, "in": input_tokens, "out": output_tokens,
                             "cr": cache_read_tokens, "cw": cache_write_tokens, "ts": ts_utc.isoformat(),
                             "reservation": str(reservation_id) if reservation_id else None})
    _lock(conn)
    prev = _one(conn, "SELECT event_id, body_digest, cost_usd, price_version FROM hq.model_usage_events"
                      " WHERE provider = %s AND request_id = %s", (provider, request_id))
    if prev is not None:
        if prev["body_digest"] != body_digest:
            raise _err(409, "usage_event_conflict")
        return {"duplicate": True, "event_id": prev["event_id"], "cost_usd": prev["cost_usd"], "price_version": prev["price_version"],
                "crossed": []}
    pr = price(conn, provider, model)
    cost = cost_of(pr, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)
    before = ledger(conn, agent_id)
    res_state = None
    if reservation_id is not None:
        r = conn.execute("SELECT state FROM hq.budget_reservations WHERE reservation_id = %s AND agent_id = %s FOR UPDATE",
                         (reservation_id, agent_id)).fetchone()
        res_state = "not_found" if r is None else ("settled" if r[0] == "active" else f"already_{r[0]}")
    try:
        with conn.transaction():
            ev = conn.execute("INSERT INTO hq.model_usage_events (provider, request_id, agent_id, gateway, key_scope, model, input_tokens,"
                              " output_tokens, cache_read_tokens, cache_write_tokens, provider_ts, price_id, price_version,"
                              " priced_by_default, cost_usd, reservation_id, tenant_id, task_id, binding_id, body_digest)"
                              " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING event_id",
                              (provider, request_id, agent_id, p.gateway, p.key_scope or "domain", model, input_tokens, output_tokens,
                               cache_read_tokens, cache_write_tokens, ts_utc, pr["price_id"], pr["price_version"], pr["is_default"],
                               cost, reservation_id if res_state == "settled" else None, tenant, task, binding, body_digest)).fetchone()
    except psycopg.errors.UniqueViolation:
        raise _err(409, "usage_event_conflict") from None   # the same provider request id, recorded by another agent
    if res_state == "settled":
        conn.execute("UPDATE hq.budget_reservations SET state = 'settled', settled_at = now(), event_id = %s WHERE reservation_id = %s",
                     (ev[0], reservation_id))
    after = ledger(conn, agent_id)
    crossed = _crossings(before, after)
    for c in crossed:
        audit(conn, p, "budget.threshold", f"crossed_{c['threshold']}", tenant=tenant,
              detail={**c, "agent": agent_id, "notify_owner": c["threshold"] >= 80, "source": "model_event"})
    deny = any(b["spent"] >= b["cap"] for b in after)
    return {"duplicate": False, "event_id": ev[0], "cost_usd": _s(cost), "price_version": pr["price_version"],
            "priced_by_default": pr["is_default"], "reservation": res_state, "tenant_id": tenant, "task_id": task,
            "key_scope": p.key_scope or "domain", "decision": "deny" if deny else "allow",
            "budgets": [_view(b) for b in after], "crossed": crossed}


# ── owner configuration and reads ─────────────────────────────────────────────────────────────────────────────────────
def set_settings(conn: psycopg.Connection, p: Principal, *, tz: str | None, reservation_ttl_seconds: int | None) -> dict:
    from .store import HQError, _one, audit, require_owner

    require_owner(p)
    try:
        with conn.transaction():
            row = _one(conn, "UPDATE hq.budget_settings SET timezone = coalesce(%s, timezone),"
                             " reservation_ttl_seconds = coalesce(%s, reservation_ttl_seconds), updated_by = %s WHERE singleton"
                             " RETURNING timezone, reservation_ttl_seconds, updated_by, updated_at",
                       (tz, reservation_ttl_seconds, p.ref))
    except psycopg.errors.CheckViolation:
        raise HQError(422, "unknown_time_zone") from None
    audit(conn, p, "budget.settings", "ok", detail={"timezone": row["timezone"], "ttl": row["reservation_ttl_seconds"]})
    return row


def add_price(conn: psycopg.Connection, p: Principal, *, price_version: str, provider: str, model: str, input_per_mtok: Decimal,
              output_per_mtok: Decimal, cache_read_per_mtok: Decimal, cache_write_per_mtok: Decimal, simulation: bool,
              effective_from: datetime | None) -> dict:
    from .store import HQError, _one, audit, require_owner

    require_owner(p)
    try:
        with conn.transaction():
            row = _one(conn, "INSERT INTO hq.model_prices (price_version, provider, model, input_per_mtok, output_per_mtok,"
                             " cache_read_per_mtok, cache_write_per_mtok, simulation, effective_from, created_by)"
                             " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, coalesce(%s, now()), %s) RETURNING *",
                       (price_version, provider, model, input_per_mtok, output_per_mtok, cache_read_per_mtok, cache_write_per_mtok,
                        simulation, effective_from, p.ref))
    except psycopg.errors.UniqueViolation:
        raise HQError(409, "price_version_exists") from None
    audit(conn, p, "usage.price", "added", detail={"version": price_version, "provider": provider, "model": model,
                                                   "simulation": simulation})
    return row


def list_prices(conn: psycopg.Connection, p: Principal) -> list[dict]:
    from .store import _all
    return _all(conn, "SELECT price_id, price_version, provider, model, input_per_mtok, output_per_mtok, cache_read_per_mtok,"
                      " cache_write_per_mtok, simulation, effective_from FROM hq.model_prices ORDER BY provider, model, effective_from")


def summary(conn: psycopg.Connection, p: Principal, *, agent_id: str | None) -> dict:
    from .store import HQError, _all

    if not p.is_owner:
        if agent_id is None:
            agent_id = p.agent_id
        if agent_id != p.agent_id:
            raise HQError(403, "usage_of_another_agent")
    tz, _ = _settings(conn)
    rows = _all(conn, "SELECT * FROM hq.usage_summary(%s)", (agent_id,))
    for r in rows:
        r["spent_usd"] = _s(Decimal(r["model_cost_usd"]) + Decimal(r["sample_cost_usd"]) + Decimal(r["lapsed_usd"]))
        start = datetime.fromisoformat(r["period_start"])
        r["period_start_local"] = start.astimezone(_zone(tz)).isoformat()
    return {"timezone": tz, "rows": rows}


def _zone(tz: str):
    from zoneinfo import ZoneInfo
    return ZoneInfo(tz)
