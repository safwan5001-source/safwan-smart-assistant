"""Temporary egress domain grants for safe external search (P2 Track C, item 8, control-plane side; HQ track 0007).

  POST /egress/grants/request   an agent (TD-A or TD-B: overseers MAY request) asks for a domain for itself, with a reason and an
                                optional task (its live session binding); pre-approved at once when a category the agent belongs
                                to covers the domain, otherwise `requested` until the OWNER decides. Never for main (DEC-18).
  POST /egress/grants/decide    owner only: approve (TTL <= 7 days, counted from the decision) or deny. Overseers and main can
                                never approve (owner_only; the database guard says the same).
  POST /egress/grants/revoke    owner only.
  POST /egress/grants/list      owner: all; an agent: its own.
  POST /egress/grants/check     the broker (for the TD-A agent it executes for) or a gateway agent for itself: is `domain`
                                allowed right now, via a category or a live grant? Task-bound grants need the same live binding.
  POST /egress/categories       owner: add a category / set its domains / its agents.
Domain rules (mirroring the engine's egress module): lowercase DNS name, IDNA-encoded, at least two labels, no IP literal, no
port / path / userinfo / wildcard, never a private or internal suffix. The broker still applies its own allowlist, DLP and
redirect checks; this is the owner-decided source of TEMPORARY additions to it.
"""
from __future__ import annotations

import ipaddress
import re
from datetime import datetime, timezone
from uuid import UUID

import psycopg

from .auth import Principal

TTL_DEFAULT = 24 * 3600
TTL_MAX = 7 * 24 * 3600
PRIVATE_SUFFIXES = ("localhost", "local", "internal", "railway.internal", "home.arpa", "lan", "intranet", "corp", "localdomain",
                    "invalid", "test", "example", "onion")
# P2-R M8: multi-tenant hosting suffixes (anyone can get a subdomain) and public second-level suffixes. A grant that includes
# subdomains of one of these would open arbitrary third-party hosts, so it is refused; an exact grant of a bare public suffix too.
# Curated (no network fetch of the full Public Suffix List at runtime); extend here.
SHARED_SUFFIXES = frozenset((
    "github.io", "githubusercontent.com", "gitlab.io", "bitbucket.io", "codeberg.page", "herokuapp.com", "vercel.app", "now.sh",
    "netlify.app", "netlify.com", "pages.dev", "workers.dev", "r2.dev", "web.app", "firebaseapp.com", "appspot.com",
    "azurewebsites.net", "cloudapp.net", "blob.core.windows.net", "cloudfront.net", "amazonaws.com", "s3.amazonaws.com",
    "storage.googleapis.com", "run.app", "blogspot.com", "wordpress.com", "wixsite.com", "weebly.com", "squarespace.com",
    "notion.site", "sharepoint.com", "glitch.me", "repl.co", "replit.app", "onrender.com", "railway.app", "up.railway.app",
    "fly.dev", "deno.dev", "supabase.co", "ngrok.io", "ngrok-free.app", "ngrok.app", "trycloudflare.com", "loca.lt",
    "surge.sh", "000webhostapp.com", "pythonanywhere.com", "neocities.org", "framer.website", "webflow.io", "carrd.co",
    "translate.goog", "duckdns.org", "no-ip.org", "dyndns.org"))
_PUBLIC_2LD_LABELS = frozenset(("com", "net", "org", "gov", "edu", "co", "ac", "med", "sch", "pub", "mil", "or", "ne", "go"))


def is_shared_suffix(d: str) -> bool:
    """True for a multi-tenant hosting suffix or a public suffix (a bare TLD or e.g. com.sa / gov.sa / co.uk)."""
    labels = d.split(".")
    return d in SHARED_SUFFIXES or len(labels) == 1 or (len(labels) == 2 and labels[0] in _PUBLIC_2LD_LABELS)


_HOST = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})")
_GRANT_COLS = ("grant_id, agent_id, domain, include_subdomains, tenant_id, task_id, reason, status, category, ttl_seconds,"
               " requested_by, requested_at, decided_by, decided_at, valid_until, revoked_by, revoked_at,"
               " (status = 'approved' AND valid_until > now()) AS active")


def _err(status: int, code: str, **extra):
    from .store import HQError
    return HQError(status, code, **extra)


def normalize_domain(raw: str) -> str:
    if not isinstance(raw, str):
        raise _err(422, "domain_invalid")
    d = raw.strip().rstrip(".")
    if any(c in d for c in ":/@?#*\\ ") or not d:
        raise _err(422, "domain_invalid")
    try:
        ipaddress.ip_address(d.strip("[]"))
        raise _err(422, "domain_is_ip_literal")
    except ValueError:
        pass
    try:
        d = d.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise _err(422, "domain_invalid") from None
    if not _HOST.fullmatch(d):
        raise _err(422, "domain_invalid")
    if any(d == s or d.endswith("." + s) for s in PRIVATE_SUFFIXES):
        raise _err(422, "domain_private")
    return d


def request_grant(conn: psycopg.Connection, p: Principal, *, agent_id: str, domain: str, include_subdomains: bool, reason: str,
                  tenant: str | None, task_id: str | None, ttl_seconds: int) -> dict:
    from .store import _one, audit

    if p.is_broker:
        raise _err(403, "broker_route_forbidden")
    if not p.is_owner and p.agent_id != agent_id:
        raise _err(403, "egress_request_of_another_agent")
    host = normalize_domain(domain)
    if is_shared_suffix(host) and (include_subdomains or host not in SHARED_SUFFIXES):
        raise _err(422, "domain_shared_suffix")              # P2-R M8: would open every tenant of a shared host / a whole public suffix
    try:
        with conn.transaction():
            r = conn.execute("SELECT * FROM hq.egress_request(%s, %s, %s, %s, %s, %s, %s)",
                             (agent_id, host, include_subdomains, reason, tenant, task_id, ttl_seconds)).fetchone()
    except psycopg.Error as exc:
        state = getattr(exc, "sqlstate", None)
        if state == "HQ429":
            raise _err(429, "egress_request_rate_limited") from None
        if state == "HQ422":
            raise _err(422, "main_is_outside_the_egress_policy") from None
        if state == "HQ409":
            raise _err(409, "task_not_assigned_to_agent") from None
        if isinstance(exc, psycopg.errors.InsufficientPrivilege):
            raise _err(403, "tenant_forbidden") from None
        if isinstance(exc, psycopg.errors.ForeignKeyViolation):
            raise _err(422, "unknown_agent") from None
        raise
    row = _one(conn, f"SELECT {_GRANT_COLS} FROM hq.egress_grants WHERE grant_id = %s", (r[0],))
    audit(conn, p, "egress.request", r[1], tenant=tenant, task=task_id,
          detail={"grant": str(r[0]), "agent": agent_id, "domain": host, "category": r[2], "notify_owner": r[1] == "requested"})
    return {"grant": row, "pre_approved": r[1] == "approved"}


def decide_grant(conn: psycopg.Connection, p: Principal, *, grant_id: UUID, decision: str, ttl_seconds: int | None) -> dict:
    from .store import _one, audit, require_owner

    require_owner(p)
    if ttl_seconds is not None and not 60 <= ttl_seconds <= TTL_MAX:
        raise _err(422, "egress_ttl_out_of_range")
    if decision == "approve":
        row = _one(conn, f"UPDATE hq.egress_grants SET status = 'approved', decided_by = %s, decided_at = now(),"
                         f" valid_until = now() + make_interval(secs => coalesce(%s, ttl_seconds))"
                         f" WHERE grant_id = %s AND status = 'requested' RETURNING {_GRANT_COLS}",
                   (p.ref, ttl_seconds, grant_id))
    else:
        row = _one(conn, f"UPDATE hq.egress_grants SET status = 'denied', decided_by = %s, decided_at = now()"
                         f" WHERE grant_id = %s AND status = 'requested' RETURNING {_GRANT_COLS}", (p.ref, grant_id))
    if row is None:
        raise _err(409, "egress_grant_not_requested")
    audit(conn, p, "egress.decide", row["status"], tenant=row["tenant_id"], detail={"grant": str(grant_id), "domain": row["domain"]})
    return row


def revoke_grant(conn: psycopg.Connection, p: Principal, *, grant_id: UUID) -> dict:
    from .store import _one, audit, require_owner

    require_owner(p)
    row = _one(conn, f"UPDATE hq.egress_grants SET status = 'revoked', revoked_by = %s, revoked_at = now()"
                     f" WHERE grant_id = %s AND status = 'approved' RETURNING {_GRANT_COLS}", (p.ref, grant_id))
    if row is None:
        raise _err(409, "egress_grant_not_approved")
    audit(conn, p, "egress.revoke", "revoked", tenant=row["tenant_id"], detail={"grant": str(grant_id), "domain": row["domain"]})
    return row


def list_grants(conn: psycopg.Connection, p: Principal, *, agent_id: str | None, active_only: bool) -> list[dict]:
    from .store import _all

    if p.is_broker:
        raise _err(403, "broker_route_forbidden")
    if not p.is_owner:
        if agent_id not in (None, p.agent_id):
            raise _err(403, "egress_grants_of_another_agent")
        agent_id = p.agent_id
    return _all(conn, f"SELECT {_GRANT_COLS} FROM hq.egress_grants WHERE (%(a)s::text IS NULL OR agent_id = %(a)s)"
                      " AND (NOT %(act)s OR (status = 'approved' AND valid_until > now())) ORDER BY requested_at DESC LIMIT 200",
                {"a": agent_id, "act": active_only})


def check(conn: psycopg.Connection, p: Principal, *, agent_id: str, domain: str, tenant: str | None, task_id: str | None) -> dict:
    """allowed via a category the agent belongs to, or a live approved grant (task-bound grants only inside that binding)."""
    from .store import _one

    if p.is_owner:
        raise _err(403, "gateway_principals_only")
    if p.agent_id != agent_id:
        raise _err(403, "egress_check_of_another_agent")
    host = normalize_domain(domain)
    if agent_id == "main":
        return {"agent_id": agent_id, "domain": host, "allowed": False, "via": None, "reason": "main_outside_policy"}
    cat = _one(conn, "SELECT a.category, d.domain FROM hq.egress_category_agents a JOIN hq.egress_category_domains d"
                     " ON d.category = a.category WHERE a.agent_id = %(a)s"
                     " AND (%(h)s = d.domain OR right(%(h)s, length(d.domain) + 1) = '.' || d.domain) ORDER BY 1 LIMIT 1",
               {"a": agent_id, "h": host})
    if cat is not None:
        return {"agent_id": agent_id, "domain": host, "allowed": True, "via": "category", "category": cat["category"]}
    g = _one(conn, "SELECT grant_id, valid_until, task_id FROM hq.egress_grants WHERE agent_id = %(a)s AND status = 'approved'"
                   " AND valid_until > now() AND (domain = %(h)s OR (include_subdomains AND right(%(h)s, length(domain) + 1) = '.' || domain))"
                   " AND (task_id IS NULL OR (tenant_id = %(t)s AND task_id = %(k)s::uuid))"
                   " ORDER BY (task_id IS NULL), valid_until DESC LIMIT 1",
             {"a": agent_id, "h": host, "t": tenant, "k": task_id})
    if g is not None:
        return {"agent_id": agent_id, "domain": host, "allowed": True, "via": "grant", "grant_id": g["grant_id"],
                "valid_until": g["valid_until"], "task_id": g["task_id"]}
    return {"agent_id": agent_id, "domain": host, "allowed": False, "via": None, "reason": "no_category_or_live_grant",
            "checked_at": datetime.now(timezone.utc).isoformat()}


def set_category(conn: psycopg.Connection, p: Principal, *, category: str, description: str, domains: list[str],
                 agents: list[str]) -> dict:
    from .store import _all, audit, require_owner

    require_owner(p)
    hosts = sorted({normalize_domain(d) for d in domains})
    if "main" in agents:
        raise _err(422, "main_is_outside_the_egress_policy")
    conn.execute("INSERT INTO hq.egress_categories (category, description, created_by) VALUES (%s, %s, %s)"
                 " ON CONFLICT (category) DO NOTHING", (category, description, p.ref))
    conn.execute("DELETE FROM hq.egress_category_domains WHERE category = %s", (category,))
    conn.execute("DELETE FROM hq.egress_category_agents WHERE category = %s", (category,))
    for h in hosts:
        conn.execute("INSERT INTO hq.egress_category_domains (category, domain) VALUES (%s, %s)", (category, h))
    try:
        with conn.transaction():
            for a in sorted(set(agents)):
                conn.execute("INSERT INTO hq.egress_category_agents (category, agent_id) VALUES (%s, %s)", (category, a))
    except psycopg.errors.ForeignKeyViolation:
        raise _err(422, "unknown_agent") from None
    audit(conn, p, "egress.category", "set", detail={"category": category, "domains": len(hosts), "agents": sorted(set(agents))})
    return {"category": category, "domains": hosts,
            "agents": [r["agent_id"] for r in _all(conn, "SELECT agent_id FROM hq.egress_category_agents WHERE category = %s"
                                                           " ORDER BY 1", (category,))]}


def search_consume(conn: psycopg.Connection, p: Principal, *, agent_id: str, query_chars: int) -> dict:
    """P2-R M7 (HQ 0009): the broker consumes one search for an ATTESTED agent before calling the provider. Persistent, per agent and
    budget-day; refused once the daily query or query-character cap would be exceeded (owner-tunable in hq.limits)."""
    if not p.is_broker:
        raise _err(403, "broker_only")
    if p.agent_id != agent_id:
        raise _err(403, "search_of_another_agent")
    r = conn.execute("SELECT allowed, queries, query_chars, max_queries, max_chars, day FROM hq.search_consume(%s, %s)",
                     (agent_id, query_chars)).fetchone()
    return {"allowed": bool(r[0]), "queries": r[1], "query_chars": r[2], "max_queries": r[3], "max_chars": r[4], "day": r[5].isoformat()}

