"""Phase 3: the quota sentinel (DEC-29 / DEC-24 / DEC-30; HQ track 0008).

  * classification is pure and conservative: a usage-window limit (Claude CLI "hit your 5-hour limit · resets …", Codex usage
    limit "try again in 3 days") marks the pool exhausted until the parsed reset; a context overflow, a plain 429 or anything
    else never does;
  * an exhaustion only extends; a probe cannot shorten it; the owner can reset it; the broker can do nothing;
  * routing: C0 (BASHT interactive) is never deferred or denied, background yields first, development is paused first and is
    capped by its share; paid pools are refused for every class;
  * capacity is calibrated from the usage the CP saw before a real exhaustion (a lower bound), never over an owner value;
  * one alert per transition; agents never see other agents' consumption.
Real API, real Postgres; no provider is called.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.hq import quota
from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, code, ok, seed

NOW = datetime(2026, 12, 1, 19, 30, tzinfo=timezone.utc)   # realistic: a 5-hour window resets within 5 h (P3-R M8 clamp)
CLAUDE_5H = "cli terminal failure: You've hit your 5-hour limit · resets 10:10pm (UTC)"


# ── pure classification ────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,kind,window,expect", [
    (CLAUDE_5H, "limit", "5h", datetime(2026, 12, 1, 22, 10, tzinfo=timezone.utc)),
    ("You've hit your weekly limit · resets Dec 3 at 9am (Asia/Riyadh)", "limit", "weekly",
     datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc)),
    ("You've hit your 5-hour limit · resets 11pm (UTC)", "limit", "5h", datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc)),
    ("Codex usage limit reached. Try again in 3 days.", "limit", "unknown", NOW + timedelta(days=3)),
    ("You've reached your usage limit; retry-after: 7200", "limit", "unknown", NOW + timedelta(seconds=7200)),
    ("rate_limit_error: You've hit your 5-hour limit", "limit", "5h", NOW + timedelta(hours=5)),
    ("weekly usage limit exhausted", "limit", "weekly", NOW + timedelta(days=7)),
])
def test_limits_are_classified_with_the_reset_instant(text, kind, window, expect):
    c = quota.classify(text, now=NOW)
    assert c["kind"] == kind and c["window"] == window and c["reset_at"] == expect, c


@pytest.mark.parametrize("text,kind", [
    ("Context overflow: prompt too large for the model (precheck).", "not_quota"),
    ("context_overflow usage limit", "not_quota"),                       # overflow wins: never marks a pool exhausted
    ("429 Too Many Requests", "transient"),
    ("rate_limit_error: overloaded", "transient"),
    ("ECONNRESET socket hang up", "other"),
    ("", "other"),
])
def test_non_limits_never_exhaust(text, kind):
    assert quota.classify(text, now=NOW)["kind"] == kind


def test_reset_time_already_passed_today_rolls_to_tomorrow_and_hints():
    c = quota.classify("You've hit your 5-hour limit · resets 12:05am (UTC)", now=NOW)
    assert c["reset_at"] == datetime(2026, 12, 2, 0, 5, tzinfo=timezone.utc) and c["provider_hint"] == "claude-cli"
    assert quota.classify("Codex usage limit, try again in 2 hours", now=NOW)["provider_hint"] == "openai"


def _pool(pid, level, allowed=True, cap=1000, dev_pct=0.0):
    return {"pool_id": pid, "level": level, "allowed": allowed, "capacity_tokens": cap, "dev_pct": dev_pct}


S = {"warn_pct": 60, "throttle_pct": 80, "critical_pct": 90, "dev_share_p1_pct": 40, "dev_share_p2_pct": 20, "default_reset_seconds": 18000}


def test_decision_table():
    ex, ok_ = _pool("P2", "exhausted"), _pool("P1", "ok")
    assert quota.decide("C0", [ex, ok_], S) == {"action": "allow", "pool": "P1", "reason": "primary_exhausted_use_P1"}
    assert quota.decide("C0", [_pool("P2", "exhausted"), _pool("P1", "exhausted")], S)["action"] == "allow"   # never blocked
    assert quota.decide("C1", [_pool("P2", "exhausted"), _pool("P1", "exhausted")], S)["action"] == "defer"
    assert quota.decide("C1", [_pool("P2", "critical"), ok_], S) == {"action": "allow", "pool": "P2", "reason": "oversight_protected"}
    assert quota.decide("C2", [_pool("P2", "throttle"), ok_], S)["pool"] == "P1"
    assert quota.decide("C2", [_pool("P2", "throttle"), _pool("P1", "throttle")], S)["action"] == "throttle"
    assert quota.decide("C2", [_pool("P2", "critical"), _pool("P1", "exhausted")], S)["action"] == "defer"
    assert quota.decide("C3", [_pool("P2", "warn"), ok_], S)["action"] == "defer"                      # background yields first
    assert quota.decide("C4", [_pool("P1", "warn"), _pool("P2", "ok")], S)["pool"] == "P2"
    assert quota.decide("C4", [_pool("P1", "ok", dev_pct=40.0), _pool("P2", "ok", dev_pct=25.0)], S)["action"] == "deny"
    assert quota.decide("C2", [_pool("P3", "ok", allowed=False)], S)["action"] == "defer"              # paid pool never used
    assert quota.decide("C0", [_pool("P3", "ok", allowed=False), ok_], S)["pool"] == "P1"


# ── API + database ─────────────────────────────────────────────────────────────────────────────────────────────────────
def _signal(hq, agent, **body):
    return hq.agent(agent, f"{P}/quota/signal", {"agent_id": agent, "kind": "error", **body}, auto_session=False)


def _events(hq, agent, provider, n, tokens):
    for _ in range(n):
        ok(hq.agent(agent, f"{P}/usage/model-events", {"agent_id": agent, "provider": provider, "model": "sim-gpt-s",
           "input_tokens": tokens, "output_tokens": 0, "request_id": "q_" + uuid.uuid4().hex,
           "ts": datetime.now(timezone.utc).isoformat()}, auto_session=False))


def _pools(hq):
    return {x["pool_id"]: x for x in ok(hq.owner(f"{P}/quota/state"))["pools"]}


def test_seeded_pools_classes_and_paid_pool_excluded(hq):
    seed(hq)
    pools = _pools(hq)
    assert pools["P3"]["allowed"] is False and pools["P3"]["billing"] == "api"
    assert all(pools[p]["level"] == "ok" and pools[p]["capacity_source"] == "unknown" for p in ("P1", "P2"))
    r = ok(hq.agent("main", f"{P}/quota/route", {"agent_id": "main", "run_kind": "interactive"}, auto_session=False))
    assert r["class"] == "C0" and r["pool"] == "P2" and r["action"] == "allow"           # live config: ChatGPT primary
    assert ok(hq.agent("miyar", f"{P}/quota/route", {"agent_id": "miyar", "run_kind": "task"}, auto_session=False))["class"] == "C1"
    assert ok(hq.agent("mizan", f"{P}/quota/route", {"agent_id": "mizan", "run_kind": "task"}, auto_session=False))["class"] == "C2"
    assert ok(hq.agent("main", f"{P}/quota/route", {"agent_id": "main", "run_kind": "background"}, auto_session=False))["class"] == "C3"


def test_limit_signal_exhausts_routes_away_and_only_extends(hq, owner_sql):
    seed(hq)
    r = ok(_signal(hq, "main", provider="openai", run_kind="interactive",
                   excerpt="Codex usage limit reached for this account. Try again in 3 days."))
    assert r["recorded"] and r["pool_id"] == "P2" and r["state"] == "exhausted" and r["changed"] is True
    until = datetime.fromisoformat(r["exhausted_until"]) if isinstance(r["exhausted_until"], str) else r["exhausted_until"]
    assert timedelta(days=2, hours=23) < until - datetime.now(timezone.utc) <= timedelta(days=3)
    route = ok(hq.agent("main", f"{P}/quota/route", {"agent_id": "main", "run_kind": "interactive"}, auto_session=False))
    assert route["action"] == "allow" and route["pool"] == "P1"                         # BASHT moves to Claude, never blocked
    assert ok(hq.agent("rawaj", f"{P}/quota/route", {"agent_id": "rawaj", "run_kind": "task"}, auto_session=False))["pool"] == "P1"
    # a shorter later limit never shortens; a probe before the reset changes nothing
    r2 = ok(_signal(hq, "mizan", provider="openai", excerpt="usage limit reached, try again in 1 hour"))
    assert r2["exhausted_until"] == r["exhausted_until"] and r2["changed"] is False
    assert ok(hq.agent("main", f"{P}/quota/signal", {"agent_id": "main", "kind": "probe_ok", "pool_id": "P2"},
                       auto_session=False))["state"] == "exhausted"
    # one audit per transition, flagged for the owner; the error text is never stored
    rows = owner_sql.execute("SELECT detail FROM hq.audit_events WHERE action = 'quota.state'").fetchall()
    assert len(rows) == 1 and rows[0][0]["notify_owner"] is True and rows[0][0]["pool"] == "P2"
    sig = owner_sql.execute("SELECT excerpt_sha256, reset_source FROM hq.quota_signals WHERE kind = 'limit'").fetchall()
    assert len(sig) == 2 and all(len(s[0]) == 64 for s in sig)
    assert owner_sql.execute("SELECT count(*) FROM hq.quota_signals WHERE excerpt_sha256 IS NULL AND kind = 'limit'").fetchone()[0] == 0


def test_non_limit_errors_never_change_a_pool(hq):
    seed(hq)
    for text in ("Context overflow: prompt too large for the model (precheck).", "429 Too Many Requests", "socket hang up"):
        r = ok(_signal(hq, "main", provider="openai", excerpt=text))
        assert r["recorded"] is False
    assert _pools(hq)["P2"]["level"] == "ok"


def test_owner_reset_and_probe_after_reset(hq, owner_sql):
    seed(hq)
    ok(_signal(hq, "main", provider="claude-cli", excerpt=CLAUDE_5H))
    assert _pools(hq)["P1"]["level"] == "exhausted"
    assert code(hq.agent("main", f"{P}/quota/owner-reset", {"pool_id": "P1"}, auto_session=False)) == "owner_only"
    assert ok(hq.owner(f"{P}/quota/owner-reset", {"pool_id": "P1"}))["state"] == "ok"
    # an expired exhaustion is routed as usable ("awaiting probe"); a successful probe clears it
    ok(_signal(hq, "main", provider="claude-cli", excerpt=CLAUDE_5H))
    owner_sql.execute("UPDATE hq.quota_pools SET exhausted_until = now() - interval '1 minute' WHERE pool_id = 'P1'")
    p1 = _pools(hq)["P1"]
    assert p1["level"] == "ok" and p1["awaiting_probe"] is True
    assert ok(hq.agent("main", f"{P}/quota/signal", {"agent_id": "main", "kind": "probe_ok", "provider": "claude-cli"},
                       auto_session=False))["state"] == "ok"
    assert _pools(hq)["P1"]["awaiting_probe"] is False


def test_principals(hq):
    seed(hq)
    assert code(hq.broker("main", f"{P}/quota/signal", {"agent_id": "main", "kind": "error", "excerpt": CLAUDE_5H})) in (
        "broker_route_forbidden", "forbidden", "route_not_for_broker", "broker_route_not_allowed")
    assert code(_signal(hq, "mizan", agent_id="rawaj", excerpt=CLAUDE_5H)) == "quota_of_another_agent"
    assert code(hq.agent("main", f"{P}/quota/route", {"agent_id": "main", "run_kind": "dev"}, auto_session=False)) == "owner_only"
    assert code(hq.agent("main", f"{P}/quota/dev-status")) == "owner_only"
    assert code(hq.agent("main", f"{P}/quota/configure", {"settings": {"warn_pct": 50}})) == "owner_only"


def test_calibration_thresholds_dev_share_and_agent_privacy(hq):
    seed(hq)
    _events(hq, "main", "claude-cli", 4, 25_000)                                        # 100k tokens visible before the hit
    ok(_signal(hq, "main", provider="claude-cli", excerpt=CLAUDE_5H))
    p1 = _pools(hq)["P1"]
    assert p1["capacity_source"] == "calibrated" and p1["capacity_tokens"] == 100_000
    ok(hq.owner(f"{P}/quota/owner-reset", {"pool_id": "P1"}))
    # usage-derived levels (capacity known): 100k used of 100k -> critical; background / dev yield, BASHT still allowed
    assert _pools(hq)["P1"]["level"] == "critical"
    ok(hq.owner(f"{P}/quota/configure", {"pools": {"P1": {"capacity_tokens": 1_000_000}}, "classes": {"main": {"class": "C0", "pools": ["P1", "P2"]}}}))
    assert _pools(hq)["P1"]["capacity_source"] == "owner" and _pools(hq)["P1"]["level"] == "ok"
    st = ok(hq.owner(f"{P}/quota/dev-status"))["pools"]
    assert {x["pool_id"]: x["dev_pause"] for x in st} == {"P1": False, "P2": False}
    st = ok(hq.owner(f"{P}/quota/dev-report", {"pool_id": "P1", "tokens": 450_000}))["pools"]   # dev 45% >= 40% share
    p1s = next(x for x in st if x["pool_id"] == "P1")
    assert p1s["dev_pause"] is True and any(r.startswith("dev_share") for r in p1s["reasons"])
    d = ok(hq.owner(f"{P}/quota/route", {"agent_id": "main", "run_kind": "dev"}))
    assert d["action"] == "allow" and d["pool"] == "P2"                                 # dev moves to its P2 share
    ok(hq.owner(f"{P}/quota/dev-report", {"pool_id": "P1", "tokens": 200_000}))         # P1 now 75% -> warn
    assert ok(hq.agent("main", f"{P}/quota/route", {"agent_id": "main", "run_kind": "background"}, auto_session=False))["action"] == "defer"
    assert ok(hq.agent("main", f"{P}/quota/route", {"agent_id": "main", "run_kind": "interactive"}, auto_session=False))["action"] == "allow"
    # an owner-set capacity is never overwritten by calibration
    _events(hq, "main", "claude-cli", 1, 60_000)
    ok(_signal(hq, "main", provider="claude-cli", excerpt=CLAUDE_5H))
    assert _pools(hq)["P1"]["capacity_tokens"] == 1_000_000
    # agents see levels but only their own consumption
    mine = {x["pool_id"]: x for x in ok(hq.agent("mizan", f"{P}/quota/state", auto_session=False))["pools"]}
    assert set(mine["P1"]["by_agent"]) <= {"mizan"}


def test_signal_log_is_append_only(hq, owner_sql):
    seed(hq)
    ok(_signal(hq, "main", provider="claude-cli", excerpt=CLAUDE_5H))
    with pytest.raises(Exception):
        owner_sql.execute("DELETE FROM hq.quota_signals")


# ── P3-R regressions ──────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text", ["Context limit reached for this conversation", "Tool call limit reached (50)",
                                  "Error 429: Rate limit reached for gpt-x on tokens per min (TPM): Limit 30000, Used 29000",
                                  "rate limit: requests per minute exceeded", "Run ceiling reached"])
def test_r_h1_non_window_limits_never_exhaust(text):
    assert quota.classify(text, now=NOW)["kind"] in ("not_quota", "transient"), text


def test_r_m8_reset_parsing_never_raises_and_is_clamped():
    for text in ("usage limit reached, try again in 99999999999 days", "weekly limit · resets Feb 30 at 25pm (Mars/Base)",
                 "You've hit your 5-hour limit · resets 13pm (UTC)", "usage limit reached; retry-after: 9999999"):
        c = quota.classify(text, now=NOW)
        assert c["kind"] == "limit" and NOW < c["reset_at"] <= NOW + timedelta(days=8), (text, c)
    assert quota.classify("You've hit your 5-hour limit · try again in 30 days", now=NOW)["reset_at"] <= NOW + timedelta(hours=6)


def test_r_h2_one_specialist_cannot_exhaust_a_shared_pool_for_long(hq, owner_sql):
    seed(hq)
    forged = ok(_signal(hq, "mizan", pool_id="P2", excerpt="Codex usage limit reached. Try again in 30 days."))
    until = forged["exhausted_until"]
    until = datetime.fromisoformat(until) if isinstance(until, str) else until
    assert forged["corroborated"] is False and until - datetime.now(timezone.utc) <= timedelta(minutes=15, seconds=5)
    # a second distinct agent corroborates within the window -> the parsed reset holds (capped by the window span)
    r = ok(_signal(hq, "rawaj", pool_id="P2", excerpt="Codex usage limit reached. Try again in 2 days."))
    until = r["exhausted_until"]
    until = datetime.fromisoformat(until) if isinstance(until, str) else until
    assert r["corroborated"] is True and until - datetime.now(timezone.utc) > timedelta(days=1)
    # an agent cannot report on a pool its class does not use; specialists never calibrate capacity
    ok(hq.owner(f"{P}/quota/configure", {"classes": {"ibdaa": {"class": "C2", "pools": ["P2"]}}}))
    assert code(_signal(hq, "ibdaa", pool_id="P1", excerpt=CLAUDE_5H)) == "quota_pool_not_used_by_agent"
    _events(hq, "mizan", "claude-cli", 3, 40_000)
    ok(_signal(hq, "mizan", provider="claude-cli", excerpt=CLAUDE_5H))
    assert _pools(hq)["P1"]["capacity_source"] == "unknown"
