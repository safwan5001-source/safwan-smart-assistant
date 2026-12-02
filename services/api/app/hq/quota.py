"""The quota sentinel (Phase 3; DEC-29, DEC-24, DEC-30; HQ track 0008).

Subscription pools (Claude Max via claude-cli, ChatGPT/Codex via OAuth) expose NO remaining-quota figure: OpenClaw learns of
exhaustion only when a call fails ("You've hit your 5-hour limit · resets 10:10pm (UTC)", "Codex usage limit … try again in
3 days"). Development (Claude Code) draws from the same Claude Max pool as production. This module turns those failure signals,
the provider-reported usage the meter already records, and development self-reports into a pool state, and answers one question
per run: may this class of work use this pool now, and if not, which pool / what to do.

  POST /quota/signal       gateway (or owner): a failed run's error excerpt (<= 400 chars, classified HERE, never stored: only
                           its sha256) or a probe result. A usage-window limit marks the pool EXHAUSTED until the parsed reset
                           instant (provider text, Retry-After, or the window default); exhaustion only ever extends.
  POST /quota/route        gateway (or owner): {agent_id, run_kind} -> allow | throttle | defer | deny, the class, the suggested
                           pool and the reason. C0 (BASHT interactive) is NEVER deferred or denied.
  POST /quota/state        gateway / owner: every pool's effective state, window usage, capacity (known / calibrated / unknown).
  POST /quota/dev-status   owner: may development run now, per pool (dev_pause), and why.
  POST /quota/dev-report   owner: development usage for a pool (tokens) so the window accounting sees it.
  POST /quota/owner-reset  owner: clear an exhaustion (e.g. after verifying the provider dashboard).
  POST /quota/configure    owner: thresholds, development shares, pool capacity / allowed, agent class and pools.

What this does NOT claim: a token count is not the subscription's real quota (the provider never tells it), so `capacity` is
either owner-set or CALIBRATED from the usage the CP saw before the last real exhaustion (a lower bound: thresholds trip early,
never late); with capacity unknown only failure signals drive the state. Nothing here is a hard spending limit: paid pools stay
`allowed=false` and are refused for every class until the owner decides otherwise.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg

from .auth import Principal

CLASSES = ("C0", "C1", "C2", "C3", "C4")
RUN_KINDS = ("interactive", "task", "background", "dev")
LEVELS = ("ok", "warn", "throttle", "critical", "exhausted")
EXCERPT_MAX = 400
CORROBORATION_WINDOW = timedelta(minutes=15)

# ── classification (pure) ──────────────────────────────────────────────────────────────────────────────────────────────
_NOT_QUOTA = re.compile(r"context[ _-]?overflow|prompt (?:is )?too (?:large|long)|context (?:window|length) exceeded|"
                        r"maximum context length|output (?:token )?limit|max_tokens|context limit|tool[ _-]?call limit|"
                        r"max(?:imum)? (?:turns|iterations|steps|tool calls)|turn limit|recursion limit|run ceiling", re.I)
# P3-R H1: per-minute throughput limits (TPM / RPM) are transient, never a usage-window exhaustion
_THROUGHPUT = re.compile(r"tokens? per min|requests? per min|\bTPM\b|\bRPM\b|per[- ]minute", re.I)
_LIMIT = re.compile(
    r"hit your (?:(?P<w1>5[- ]hour|five[- ]hour|weekly|daily|monthly|session|opus|sonnet)\s+)?(?:usage\s+)?limit|"
    r"(?P<w2>5[- ]hour|weekly|daily|monthly)\s+(?:usage\s+)?(?:limit|window)|"
    r"usage (?:limit|window|cap)\s*(?:reached|exhausted|exceeded|hit)?|"
    r"codex usage limit|quota (?:exceeded|exhausted|reached)|insufficient[_ ]quota|"
    r"(?:usage|plan|subscription|weekly|daily|monthly|5[- ]hour|session) limit (?:reached|exceeded|exhausted)|"
    r"rate[_ ]limit[_ ]exceeded.*(?:usage|plan|subscription)|exceeded your (?:current )?(?:quota|plan)", re.I)
_TRANSIENT = re.compile(r"\b429\b|rate[_ ]?limit|too many requests|overloaded|\b529\b", re.I)
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_RESET_AT = re.compile(
    r"resets?\s+(?:at\s+|on\s+)?(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2}),?\s+"
    r"(?:at\s+)?)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?\s*(?:\((?P<tz>[A-Za-z][A-Za-z0-9_/+-]{0,40})\)|"
    r"(?P<tz2>UTC|GMT))?", re.I)
_RESET_IN = re.compile(r"(?:try again|retry|resets?|available again)\s+in\s+(?:about\s+)?(?P<n>\d+(?:\.\d+)?)\s*"
                       r"(?P<u>seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d)\b", re.I)
_RETRY_AFTER = re.compile(r"retry[- ]after[:=\s]+(?P<s>\d{1,7})\b", re.I)
_WINDOW_SPAN = {"5h": timedelta(hours=5), "daily": timedelta(days=1), "weekly": timedelta(days=7), "monthly": timedelta(days=30)}
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _window(match: re.Match | None, text: str) -> str:
    w = ((match and (match.group("w1") or match.group("w2"))) or "").lower()
    if not w:
        m = re.search(r"5[- ]hour|five[- ]hour|weekly|daily|monthly", text, re.I)
        w = m.group(0).lower() if m else ""
    if w.startswith(("5", "five", "session")):
        return "5h"
    return w if w in ("daily", "weekly", "monthly") else "unknown"


def _zone(name: str | None):
    if not name or name.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


_MAX_SPAN = {"5h": timedelta(hours=6), "daily": timedelta(hours=26), "weekly": timedelta(days=8), "monthly": timedelta(days=31)}


def parse_reset(text: str, now: datetime, window: str, default_seconds: int) -> tuple[datetime, str]:
    """P3-R M8: never raises; the instant is clamped to (now, now + the window's maximum span] (unknown window: 8 days)."""
    try:
        at, src = _parse_reset(text, now, window, default_seconds)
    except (OverflowError, ValueError, ZeroDivisionError):
        at, src = now + _WINDOW_SPAN.get(window, timedelta(seconds=default_seconds)), "default"
    cap = now + _MAX_SPAN.get(window, timedelta(days=8))
    if at <= now:
        at, src = now + _WINDOW_SPAN.get(window, timedelta(seconds=default_seconds)), "default"
    return min(at, cap), src


def _parse_reset(text: str, now: datetime, window: str, default_seconds: int) -> tuple[datetime, str]:
    """The absolute reset instant: provider wording first, then Retry-After, then the window default. Always in the future."""
    m = _RESET_IN.search(text)
    if m:
        u = m.group("u").lower()[0]
        return now + timedelta(seconds=float(m.group("n")) * _UNIT[u]), "provider_text"
    m = _RESET_AT.search(text)
    if m and (m.group("ap") or m.group("m") or m.group("tz") or m.group("tz2")):
        tz = _zone(m.group("tz") or m.group("tz2"))
        if tz is not None:
            h = int(m.group("h")); mi = int(m.group("m") or 0); ap = (m.group("ap") or "").lower()
            if ap == "pm" and h < 12:
                h += 12
            elif ap == "am" and h == 12:
                h = 0
            if 0 <= h <= 23 and 0 <= mi <= 59:
                local_now = now.astimezone(tz)
                if m.group("mon"):
                    mon, day = _MONTHS[m.group("mon").lower()[:3]], int(m.group("day"))
                    for year in (local_now.year, local_now.year + 1):
                        try:
                            cand = datetime(year, mon, day, h, mi, tzinfo=tz)
                        except ValueError:
                            break
                        if cand > now:
                            return cand.astimezone(timezone.utc), "provider_text"
                else:
                    cand = local_now.replace(hour=h, minute=mi, second=0, microsecond=0)
                    if cand <= now:
                        cand += timedelta(days=1)
                    return cand.astimezone(timezone.utc), "provider_text"
    m = _RETRY_AFTER.search(text)
    if m and int(m.group("s")) > 0:
        return now + timedelta(seconds=int(m.group("s"))), "retry_after"
    return now + _WINDOW_SPAN.get(window, timedelta(seconds=default_seconds)), "default"


def classify(excerpt: str, *, now: datetime | None = None, default_seconds: int = 18000) -> dict:
    """Pure. {kind: limit | transient | not_quota | other, window, reset_at?, reset_source?, provider_hint?}.
    `not_quota` (context overflow, output limits) is checked first: those must never mark a pool exhausted."""
    now = now or datetime.now(timezone.utc)
    text = " ".join(str(excerpt or "")[:EXCERPT_MAX].split())
    hint = ("claude-cli" if re.search(r"claude|anthropic|hit your .*limit", text, re.I)
            else "openai" if re.search(r"codex|chatgpt|openai|gpt-", text, re.I) else None)
    if _NOT_QUOTA.search(text):
        return {"kind": "not_quota", "window": None, "provider_hint": hint}
    if _THROUGHPUT.search(text):
        return {"kind": "transient", "window": None, "provider_hint": hint}
    lm = _LIMIT.search(text)
    if lm:
        w = _window(lm, text)
        at, src = parse_reset(text, now, w, default_seconds)
        return {"kind": "limit", "window": w, "reset_at": at, "reset_source": src, "provider_hint": hint}
    if _TRANSIENT.search(text):
        return {"kind": "transient", "window": None, "provider_hint": hint}
    return {"kind": "other", "window": None, "provider_hint": hint}


# ── database helpers ───────────────────────────────────────────────────────────────────────────────────────────────────
def _err(status: int, code: str, **extra: Any):
    from .store import HQError
    return HQError(status, code, **extra)


_SETTING_COLS = ("warn_pct", "throttle_pct", "critical_pct", "dev_share_p1_pct", "dev_share_p2_pct", "default_reset_seconds")


def _settings(conn: psycopg.Connection) -> dict:
    return dict(zip(_SETTING_COLS, conn.execute(f"SELECT {', '.join(_SETTING_COLS)} FROM hq.quota_settings").fetchone()))


def _pools(conn: psycopg.Connection) -> list[dict]:
    cols = ("pool_id", "label", "billing", "providers", "allowed", "window_seconds", "capacity_tokens", "capacity_source",
            "state", "exhausted_until", "state_reason", "state_changed_at")
    rows = conn.execute(f"SELECT {', '.join(cols)} FROM hq.quota_pools ORDER BY pool_id").fetchall()
    return [dict(zip(cols, r)) for r in rows]


def pool_for_provider(pools: list[dict], provider: str | None) -> str | None:
    if not provider:
        return None
    for p in pools:
        if provider in p["providers"]:
            return p["pool_id"]
    return None


def _usage(conn: psycopg.Connection, pool_id: str) -> dict:
    r = conn.execute("SELECT model_tokens, dev_tokens, by_agent FROM hq.quota_window_usage(%s)", (pool_id,)).fetchone()
    return {"model_tokens": int(r[0]), "dev_tokens": int(r[1]), "by_agent": r[2]} if r else {"model_tokens": 0, "dev_tokens": 0, "by_agent": {}}


def _level(pct: float | None, s: dict) -> str:
    if pct is None:
        return "ok"
    if pct >= s["critical_pct"]:
        return "critical"
    if pct >= s["throttle_pct"]:
        return "throttle"
    if pct >= s["warn_pct"]:
        return "warn"
    return "ok"


def _effective(conn: psycopg.Connection, p: Principal, pool: dict, s: dict, now: datetime) -> dict:
    """Effective state = stored exhaustion (until its reset; then 'ok' awaiting a probe) or the usage-derived level."""
    u = _usage(conn, pool["pool_id"])
    used = u["model_tokens"] + u["dev_tokens"]
    cap = pool["capacity_tokens"]
    pct = round(100.0 * used / cap, 1) if cap else None
    dev_pct = round(100.0 * u["dev_tokens"] / cap, 1) if cap else None
    if pool["state"] == "exhausted" and pool["exhausted_until"] and pool["exhausted_until"] > now:
        level, awaiting = "exhausted", False
    else:
        level, awaiting = _level(pct, s), pool["state"] == "exhausted"
        if not awaiting and level != pool["state"] and not p.is_dispatcher:   # the dispatcher never changes quota state
            _transition(conn, p, pool["pool_id"], level, None, f"usage {pct}% of {cap}")
    return {"pool_id": pool["pool_id"], "label": pool["label"], "billing": pool["billing"], "allowed": pool["allowed"],
            "level": level, "awaiting_probe": awaiting, "exhausted_until": pool["exhausted_until"],
            "window_seconds": pool["window_seconds"], "used_tokens": used, "model_tokens": u["model_tokens"],
            "dev_tokens": u["dev_tokens"], "by_agent": u["by_agent"], "capacity_tokens": cap,
            "capacity_source": pool["capacity_source"], "used_pct": pct, "dev_pct": dev_pct}


def _transition(conn: psycopg.Connection, p: Principal, pool_id: str, kind: str, reset_at: datetime | None, reason: str,
                *, calibrate: bool = False) -> dict:
    from .store import audit

    r = conn.execute("SELECT pool_id, state, exhausted_until, changed FROM hq.quota_apply_signal(%s, %s, %s, %s, %s, %s)",
                     (pool_id, kind, reset_at, reason, p.short_ref, calibrate)).fetchone()
    out = {"pool_id": r[0], "state": r[1], "exhausted_until": r[2], "changed": bool(r[3])}
    if out["changed"]:
        notify = out["state"] in ("exhausted", "critical") or (out["state"] == "ok" and kind in ("probe_ok", "owner_reset"))
        audit(conn, p, "quota.state", out["state"], detail={"pool": pool_id, "cause": kind, "reason": reason[:120],
              "until": out["exhausted_until"].isoformat() if out["exhausted_until"] else None, "notify_owner": notify})
    return out


def _require_gateway_or_owner(p: Principal, agent_id: str | None) -> None:
    if p.is_broker:
        raise _err(403, "broker_route_forbidden")
    if p.is_owner:
        return
    if p.is_dispatcher:
        raise _err(403, "dispatcher_route_forbidden")
    if not p.is_gateway_agent:
        raise _err(403, "gateway_principals_only")
    if agent_id is not None and p.agent_id != agent_id:
        raise _err(403, "quota_of_another_agent")


# ── operations ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def signal(conn: psycopg.Connection, p: Principal, *, agent_id: str, kind: str, provider: str | None, run_kind: str | None,
           excerpt: str | None, pool_id: str | None = None) -> dict:
    """kind: error (classify the excerpt) | probe_ok | probe_fail."""
    _require_gateway_or_owner(p, agent_id)
    now = datetime.now(timezone.utc)
    s = _settings(conn)
    pools = _pools(conn)
    if kind == "error":
        c = classify(excerpt or "", now=now, default_seconds=s["default_reset_seconds"])
        pool = pool_id or pool_for_provider(pools, provider) or pool_for_provider(pools, c.get("provider_hint"))
        result = {"classification": c["kind"], "window": c.get("window"), "pool_id": pool}
        if c["kind"] != "limit":
            return {**result, "recorded": False}          # transient / not quota / other: never changes a pool
        if pool is None:
            raise _err(422, "quota_pool_unknown", provider=provider)
        trusted = p.is_owner or agent_id == "main"
        if not p.is_owner:
            # P3-R H2: an agent can only report on a pool its own class uses
            r = conn.execute("SELECT pools FROM hq.quota_agent_classes WHERE agent_id = %s", (agent_id,)).fetchone()
            if r is None or pool not in list(r[0]):
                raise _err(403, "quota_pool_not_used_by_agent", pool_id=pool)
        digest = hashlib.sha256((excerpt or "").encode()).hexdigest()
        conn.execute("INSERT INTO hq.quota_signals (pool_id, kind, agent_id, run_kind, window_kind, reset_at, reset_source,"
                     " excerpt_sha256, principal) VALUES (%s, 'limit', %s, %s, %s, %s, %s, %s, %s)",
                     (pool, agent_id, run_kind, c["window"], c["reset_at"], c["reset_source"], digest, p.short_ref))
        reset_at, why, corroborated = c["reset_at"], f"{c['window']} limit ({c['reset_source']})", True
        if not trusted:
            # P3-R H2: one specialist's word cannot exhaust a shared pool for long. Uncorroborated, the exhaustion lasts at most
            # CORROBORATION_WINDOW; corroborated by a second distinct agent (or BASHT / the owner) in that window, the parsed reset holds.
            n = conn.execute("SELECT hq.quota_limit_reporters(%s, %s)", (pool, CORROBORATION_WINDOW)).fetchone()[0]
            if n < 2:
                reset_at, why, corroborated = min(reset_at, now + CORROBORATION_WINDOW), why + " uncorroborated", False
        calibrate = trusted and c["window"] in ("5h", "daily")     # P3-R M1: only BASHT / owner observations, short windows
        t = _transition(conn, p, pool, "limit", reset_at, why, calibrate=calibrate)
        return {**result, "recorded": True, "reset_at": reset_at, "reset_source": c["reset_source"], "corroborated": corroborated, **t}
    if kind in ("probe_ok", "probe_fail"):
        pool = pool_id or pool_for_provider(pools, provider)
        if pool is None:
            raise _err(422, "quota_pool_unknown", provider=provider)
        conn.execute("INSERT INTO hq.quota_signals (pool_id, kind, agent_id, run_kind, principal) VALUES (%s, %s, %s, %s, %s)",
                     (pool, kind, agent_id, run_kind, p.short_ref))
        return {"pool_id": pool, "recorded": True, **_transition(conn, p, pool, kind, None, kind)}
    raise _err(422, "quota_signal_kind_invalid")


def state(conn: psycopg.Connection, p: Principal) -> dict:
    if p.is_broker:
        raise _err(403, "broker_route_forbidden")
    now = datetime.now(timezone.utc)
    s = _settings(conn)
    pools = [_effective(conn, p, x, s, now) for x in _pools(conn)]
    if not p.is_owner:                                   # agents see levels, not other agents' consumption
        for x in pools:
            x["by_agent"] = {k: v for k, v in x["by_agent"].items() if k == p.agent_id}
    return {"pools": pools, "settings": s, "at": now}


def _class_of(conn: psycopg.Connection, agent_id: str, run_kind: str) -> tuple[str, list[str]]:
    r = conn.execute("SELECT class, pools FROM hq.quota_agent_classes WHERE agent_id = %s", (agent_id,)).fetchone()
    if r is None:
        raise _err(404, "quota_agent_unknown")
    cls, pools = r[0], list(r[1])
    if run_kind == "background":
        cls = "C3"
    elif run_kind == "dev":
        cls = "C4"
    return cls, pools


def decide(cls: str, chain: list[dict], s: dict) -> dict:
    """Pure decision over the class's ordered pools (each an effective-state dict). Never defers or denies C0."""
    usable = [x for x in chain if x["allowed"]]
    rank = {lvl: i for i, lvl in enumerate(LEVELS)}
    first_ok = next((x for x in usable if x["level"] != "exhausted"), None)
    if cls == "C0":
        if first_ok is None:
            return {"action": "allow", "pool": usable[0]["pool_id"] if usable else None, "reason": "c0_all_pools_exhausted_notify_owner"}
        return {"action": "allow", "pool": first_ok["pool_id"],
                "reason": "primary" if first_ok is usable[0] else f"primary_{usable[0]['level']}_use_{first_ok['pool_id']}"}
    if cls == "C1":
        if first_ok is None:
            return {"action": "defer", "pool": None, "reason": "all_pools_exhausted"}
        return {"action": "allow", "pool": first_ok["pool_id"], "reason": "oversight_protected"}
    if cls == "C2":
        below = next((x for x in usable if rank[x["level"]] < rank["throttle"]), None)
        if below is not None:
            return {"action": "allow", "pool": below["pool_id"], "reason": "ok" if below is usable[0] else "moved_off_throttled_pool"}
        crit = next((x for x in usable if rank[x["level"]] < rank["critical"]), None)
        if crit is not None:
            return {"action": "throttle", "pool": crit["pool_id"], "reason": "throttle_level_everywhere"}
        return {"action": "defer", "pool": None, "reason": "critical_or_exhausted_everywhere"}
    if cls == "C3":
        head = usable[0] if usable else None
        if head is not None and head["level"] == "ok":
            return {"action": "allow", "pool": head["pool_id"], "reason": "ok"}
        return {"action": "defer", "pool": None, "reason": f"background_yields_at_{head['level'] if head else 'no_pool'}"}
    # C4 development: yields first; its own share is capped per pool
    for x in usable:
        share = s["dev_share_p1_pct"] if x["pool_id"] == "P1" else s["dev_share_p2_pct"] if x["pool_id"] == "P2" else 100
        if x["level"] == "ok" and (x["dev_pct"] is None or x["dev_pct"] < share):
            return {"action": "allow", "pool": x["pool_id"], "reason": "ok" if x["capacity_tokens"] else "ok_capacity_unknown_signals_only"}
    return {"action": "deny", "pool": None, "reason": "dev_pause"}


def route(conn: psycopg.Connection, p: Principal, *, agent_id: str, run_kind: str) -> dict:
    if not (p.is_dispatcher and run_kind == "task"):      # Phase 4 M9: the dispatcher asks only the `task` route, read-only
        _require_gateway_or_owner(p, agent_id)
    if run_kind not in RUN_KINDS:
        raise _err(422, "run_kind_invalid")
    if run_kind == "dev" and not p.is_owner:
        raise _err(403, "owner_only")
    now = datetime.now(timezone.utc)
    s = _settings(conn)
    cls, order = _class_of(conn, agent_id, run_kind)
    eff = {x["pool_id"]: x for x in (_effective(conn, p, y, s, now) for y in _pools(conn))}
    chain = [eff[pid] for pid in order if pid in eff]
    d = decide(cls, chain, s)
    return {"agent_id": agent_id, "run_kind": run_kind, "class": cls, **d,
            "pools": [{k: x[k] for k in ("pool_id", "level", "allowed", "exhausted_until", "used_pct")} for x in chain]}


def dev_status(conn: psycopg.Connection, p: Principal) -> dict:
    from .store import require_owner

    require_owner(p)
    now = datetime.now(timezone.utc)
    s = _settings(conn)
    out = []
    for x in (_effective(conn, p, y, s, now) for y in _pools(conn)):
        if x["billing"] != "subscription":
            continue
        share = s["dev_share_p1_pct"] if x["pool_id"] == "P1" else s["dev_share_p2_pct"] if x["pool_id"] == "P2" else 100
        reasons = []
        if x["level"] != "ok":
            reasons.append(f"pool_{x['level']}")
        if x["dev_pct"] is not None and x["dev_pct"] >= share:
            reasons.append(f"dev_share_{x['dev_pct']}%>={share}%")
        out.append({"pool_id": x["pool_id"], "dev_pause": bool(reasons), "reasons": reasons, "level": x["level"],
                    "used_pct": x["used_pct"], "dev_pct": x["dev_pct"], "capacity_source": x["capacity_source"],
                    "exhausted_until": x["exhausted_until"]})
    return {"pools": out, "at": now}


def dev_report(conn: psycopg.Connection, p: Principal, *, pool_id: str, tokens: int) -> dict:
    from .store import require_owner

    require_owner(p)
    conn.execute("INSERT INTO hq.quota_signals (pool_id, kind, run_kind, dev_tokens, principal) VALUES (%s, 'dev_report', 'dev', %s, %s)",
                 (pool_id, tokens, p.short_ref))
    return dev_status(conn, p)


def owner_reset(conn: psycopg.Connection, p: Principal, *, pool_id: str) -> dict:
    from .store import require_owner

    require_owner(p)
    conn.execute("INSERT INTO hq.quota_signals (pool_id, kind, principal) VALUES (%s, 'owner_reset', %s)", (pool_id, p.short_ref))
    return _transition(conn, p, pool_id, "owner_reset", None, "owner reset")


def configure(conn: psycopg.Connection, p: Principal, *, settings: dict | None, pools: dict | None, classes: dict | None) -> dict:
    from .store import audit, require_owner

    require_owner(p)
    if settings:
        allowed = {"warn_pct", "throttle_pct", "critical_pct", "dev_share_p1_pct", "dev_share_p2_pct", "default_reset_seconds"}
        cols = {k: v for k, v in settings.items() if k in allowed}
        if cols:
            sets = ", ".join(f"{k} = %({k})s" for k in cols)
            conn.execute(f"UPDATE hq.quota_settings SET {sets}, updated_by = 'owner', updated_at = now()", cols)
    for pid, cfg in (pools or {}).items():
        allowed = {"allowed", "capacity_tokens", "window_seconds", "providers"}
        cols = {k: v for k, v in cfg.items() if k in allowed}
        if "capacity_tokens" in cols:
            cols["capacity_source"] = "owner" if cols["capacity_tokens"] else "unknown"
        if cols:
            sets = ", ".join(f"{k} = %({k})s" for k in cols)
            if conn.execute(f"UPDATE hq.quota_pools SET {sets}, updated_by = 'owner' WHERE pool_id = %(pid)s",
                            {**cols, "pid": pid}).rowcount != 1:
                raise _err(404, "quota_pool_unknown")
    for aid, cfg in (classes or {}).items():
        if conn.execute("UPDATE hq.quota_agent_classes SET class = %s, pools = %s, updated_by = 'owner', updated_at = now()"
                        " WHERE agent_id = %s", (cfg["class"], cfg["pools"], aid)).rowcount != 1:
            raise _err(404, "quota_agent_unknown")
    audit(conn, p, "quota.configure", "ok", detail={"settings": sorted((settings or {}).keys()), "pools": sorted((pools or {}).keys()),
          "classes": sorted((classes or {}).keys())})
    return state(conn, p)
