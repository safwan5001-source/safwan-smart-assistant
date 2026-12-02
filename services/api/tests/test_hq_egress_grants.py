"""P2 Track C, item 8 (control-plane side): temporary egress domain grants (HQ track 0007).

An agent requests a domain (reason, optional task, TTL); the OWNER approves (or a pre-approved category covers it); the broker
asks POST /egress/grants/check. Overseers may request but never approve; main is outside the policy (DEC-18).
"""
import uuid

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, agent_principal, as_principal, code, new_task, ok, seed, start


def _req(hq, agent, domain, **kw):
    return hq.agent(agent, f"{P}/egress/grants/request", {"agent_id": agent, "domain": domain, "reason": "research for task", **kw},
                    auto_session=False)


def _check(hq, agent, domain, via="broker", **kw):
    body = {"agent_id": agent, "domain": domain, **kw}
    return ok((hq.broker if via == "broker" else hq.agent)(agent, f"{P}/egress/grants/check", body, auto_session=False))


def test_request_approve_check_expire_and_revoke(hq, owner_sql):
    seed(hq)
    assert _check(hq, "rawaj", "www.thinkwithgoogle.com")["allowed"] is False
    g = ok(_req(hq, "rawaj", "thinkwithgoogle.com", include_subdomains=True, ttl_seconds=3600))
    assert g["pre_approved"] is False and g["grant"]["status"] == "requested"
    assert _check(hq, "rawaj", "thinkwithgoogle.com")["allowed"] is False                  # requested is not approved
    gid = g["grant"]["grant_id"]
    d = ok(hq.owner(f"{P}/egress/grants/decide", {"grant_id": gid, "decision": "approve", "ttl_seconds": 600}))
    assert d["status"] == "approved" and d["active"] is True
    c = _check(hq, "rawaj", "www.thinkwithgoogle.com")
    assert (c["allowed"], c["via"], c["grant_id"]) == (True, "grant", gid)
    assert _check(hq, "mimar", "thinkwithgoogle.com")["allowed"] is False                 # another agent: no
    assert _check(hq, "rawaj", "evilthinkwithgoogle.com")["allowed"] is False             # not a subdomain
    assert code(hq.owner(f"{P}/egress/grants/decide", {"grant_id": gid, "decision": "deny"})) == "egress_grant_not_requested"
    ok(hq.owner(f"{P}/egress/grants/revoke", {"grant_id": gid}))
    assert _check(hq, "rawaj", "thinkwithgoogle.com")["allowed"] is False
    # expiry: an approved grant past valid_until no longer allows (guard bypassed only to move the clock)
    g2 = ok(_req(hq, "rawaj", "semrush.com"))["grant"]["grant_id"]
    ok(hq.owner(f"{P}/egress/grants/decide", {"grant_id": g2, "decision": "approve"}))
    assert _check(hq, "rawaj", "semrush.com")["allowed"] is True
    owner_sql.execute("SET session_replication_role = replica")
    owner_sql.execute("UPDATE hq.egress_grants SET valid_until = now() - interval '1 second' WHERE grant_id = %s", (g2,))
    owner_sql.execute("SET session_replication_role = origin")
    assert _check(hq, "rawaj", "semrush.com")["allowed"] is False


def test_pre_approved_category_and_the_engine_lists(hq):
    seed(hq)
    c = _check(hq, "mizan", "www.zatca.gov.sa")
    assert (c["allowed"], c["via"], c["category"]) == (True, "category", "official")
    assert _check(hq, "rawaj", "zatca.gov.sa")["allowed"] is False                     # rawaj is in `research`, not `official`
    g = ok(_req(hq, "mizan", "sama.gov.sa"))
    assert g["pre_approved"] is True and g["grant"]["category"] == "official" and g["grant"]["decided_by"] == "category:official"
    # the owner manages categories
    ok(hq.owner(f"{P}/egress/categories", {"category": "market", "description": "market data", "domains": ["Statista.COM."],
                                            "agents": ["rawaj"]}))
    assert _check(hq, "rawaj", "statista.com")["via"] == "category"
    assert code(hq.agent("main", f"{P}/egress/categories", {"category": "x1", "description": "d", "domains": [], "agents": []})) \
        == "owner_only"


def test_overseers_may_request_but_never_approve_and_main_is_outside(hq, hq_db):
    seed(hq)
    g = ok(_req(hq, "haseen", "cve.org"))["grant"]
    assert g["status"] == "requested"
    for who in ("haseen", "miyar", "main", "rawaj"):
        assert code(hq.agent(who, f"{P}/egress/grants/decide", {"grant_id": g["grant_id"], "decision": "approve"})) == "owner_only"
    assert code(hq.broker("mizan", f"{P}/egress/grants/decide", {"grant_id": g["grant_id"], "decision": "approve"})) \
        == "broker_route_forbidden"
    # in the database too: an overseer principal cannot approve with raw SQL
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with as_principal(hq_db.runtime_dsn, agent_principal("haseen")) as c:
            c.execute("SELECT hq.egress_request('rawaj', 'x-evil.com', false, 'r', NULL, NULL, 600)")
    with as_principal(hq_db.runtime_dsn, agent_principal("haseen")) as c:
        assert c.execute("UPDATE hq.egress_grants SET status = 'approved'").rowcount == 0     # RLS: owner only
    assert code(_req(hq, "rawaj", "cve.org", agent_id="mimar")) in ("egress_request_of_another_agent",)
    assert code(_req(hq, "main", "example-news.com")) == "main_is_outside_the_egress_policy"
    assert _check(hq, "main", "zatca.gov.sa")["reason"] == "main_outside_policy"
    assert code(hq.owner(f"{P}/egress/grants/check", {"agent_id": "rawaj", "domain": "cve.org"})) == "gateway_principals_only"
    assert code(hq.broker("mizan", f"{P}/egress/grants/check", {"agent_id": "rawaj", "domain": "cve.org"})) \
        == "egress_check_of_another_agent"
    assert ok(hq.agent("haseen", f"{P}/egress/grants/list", {}))["grants"][0]["domain"] == "cve.org"
    assert code(hq.agent("haseen", f"{P}/egress/grants/list", {"agent_id": "rawaj"})) == "egress_grants_of_another_agent"


@pytest.mark.parametrize("bad", ["localhost", "10.0.0.1", "foo", "a.internal", "x.railway.internal", "*.example.org",
                                 "evil.com:8443", "evil.com/path", "user@evil.com", "my.test"])
def test_domain_rules(hq, bad):
    seed(hq)
    assert _req(hq, "rawaj", bad).status_code == 422


@pytest.mark.parametrize("domain,subs,ok_", [("github.io", True, False), ("herokuapp.com", True, False), ("com.sa", False, False),
                                            ("gov.sa", True, False), ("vercel.app", True, False), ("github.io", False, True),
                                            ("myorg.github.io", True, True), ("zatca.gov.sa", True, True)])
def test_shared_hosting_and_public_suffixes(hq, domain, subs, ok_):
    """P2-R M8: a grant that would open every tenant of a shared host (or a whole public suffix) is refused."""
    seed(hq)
    r = _req(hq, "rawaj", domain, include_subdomains=subs)
    if ok_:
        ok(r)
    else:
        assert r.status_code == 422 and code(r) == "domain_shared_suffix"


def test_idn_domains_are_punycoded(hq):
    seed(hq)
    g = ok(_req(hq, "rawaj", "مثال.السعودية"))["grant"]
    assert g["domain"].startswith("xn--") and g["domain"].count("xn--") == 2


def test_task_bound_grants_apply_only_inside_that_binding(hq):
    seed(hq)
    t = new_task(hq, assignee="rawaj", tenant="beta")
    start(hq, t, tenant="beta")
    key = "hook:hq:" + uuid.uuid4().hex[:10]
    ok(hq.owner(f"{P}/sessions/bind", {"agent_id": "rawaj", "session_key": key, "tenant_id": "beta", "task_id": t["task_id"]}))
    g = ok(_req(hq, "rawaj", "similarweb.com", session_key=key))["grant"]
    assert (g["tenant_id"], g["task_id"]) == ("beta", t["task_id"])
    ok(hq.owner(f"{P}/egress/grants/decide", {"grant_id": g["grant_id"], "decision": "approve"}))
    assert _check(hq, "rawaj", "similarweb.com", session_key=key)["allowed"] is True
    assert _check(hq, "rawaj", "similarweb.com")["allowed"] is False                    # no binding presented
    assert code(_req(hq, "rawaj", "x-other.com", tenant_id="beta")) == "session_binding_required"


def test_request_rate_limit(hq, owner_sql):
    seed(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 3 WHERE name = 'egress_requests_per_agent_per_hour'")
    for i in range(3):
        ok(_req(hq, "ibdaa", f"site{i}-example.com"))
    assert code(_req(hq, "ibdaa", "site9-example.com")) == "egress_request_rate_limited"


def test_search_meter_is_persistent_atomic_and_broker_only(hq, owner_sql):
    """P2-R M7 (HQ 0009): the broker consumes per attested agent and day; caps hold across restarts (DB state); refusals counted."""
    seed(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 3 WHERE name = 'search_queries_per_agent_per_day'")
    owner_sql.execute("UPDATE hq.limits SET value = 250 WHERE name = 'search_query_chars_per_agent_per_day'")
    body = {"agent_id": "rawaj", "query_chars": 100}
    assert ok(hq.broker("rawaj", f"{P}/egress/search/consume", body))["allowed"] is True
    assert ok(hq.broker("rawaj", f"{P}/egress/search/consume", body))["allowed"] is True
    r = ok(hq.broker("rawaj", f"{P}/egress/search/consume", body))                # 300 chars > 250: refused
    assert r["allowed"] is False and r["query_chars"] == 200
    assert ok(hq.broker("rawaj", f"{P}/egress/search/consume", {"agent_id": "rawaj", "query_chars": 40}))["allowed"] is True
    assert ok(hq.broker("rawaj", f"{P}/egress/search/consume", {"agent_id": "rawaj", "query_chars": 1}))["allowed"] is False  # 4th query
    assert ok(hq.broker("mimar", f"{P}/egress/search/consume", {"agent_id": "mimar", "query_chars": 1}))["allowed"] is True  # per agent
    row = owner_sql.execute("SELECT queries, query_chars, refused FROM hq.search_usage WHERE agent_id = 'rawaj'").fetchone()
    assert row == (3, 240, 2)
    assert code(hq.broker("rawaj", f"{P}/egress/search/consume", {"agent_id": "mimar", "query_chars": 1})) == "search_of_another_agent"
    assert code(hq.agent("rawaj", f"{P}/egress/search/consume", body, auto_session=False)) in ("broker_only", "forbidden")
