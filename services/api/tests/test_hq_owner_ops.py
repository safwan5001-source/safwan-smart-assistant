"""Pilot owner operations (app/hq/owner_ops.py through app/hq/owner_call.py): the allow-listed `post`, `pilot-bootstrap`,
`kill-switch-drill`, `whoami-owner`, and the knowledge files committed under hq-knowledge/pilot/."""
from __future__ import annotations

import hashlib
import json
import urllib.parse
from pathlib import Path
from uuid import uuid4

import pytest

from app.hq import owner_call, owner_ops
from tests.hq_support import *  # noqa: F403
from tests.hq_support import OWNER_ACCOUNT, P, SVC_SECRET

API = Path(__file__).resolve().parents[1]
PLAN = API / "docs/hq/pilot_plan.json"
KNOWLEDGE = API / "hq-knowledge/pilot"
BASE = "http://safwan-api.railway.internal:8000" + P


def _sender(hq, log=None, rewrite=None):
    def send(method, url, headers, body):
        path = urllib.parse.urlsplit(url).path
        if log is not None:
            log.append((method, path.removeprefix(P), json.loads(body) if body else None))
        r = hq.c.request(method, path, content=body, headers=headers)
        content = r.content
        if rewrite is not None:
            content = rewrite(path.removeprefix(P), content)
        return r.status_code, content
    return send


def _env(monkeypatch):
    monkeypatch.setenv("HQ_CP_URL", BASE)
    monkeypatch.setenv("SERVICE_AUTH_SECRET", SVC_SECRET)
    monkeypatch.setenv("HQ_OWNER_ACCOUNT_ID", str(OWNER_ACCOUNT))
    monkeypatch.delenv("OWNER_OPS_ARGS", raising=False)


def _run(hq, args, log=None, rewrite=None):
    out: list[str] = []
    rc = owner_call.main(args, send=_sender(hq, log, rewrite), out=out.append)
    assert SVC_SECRET not in "".join(out)
    return rc, [json.loads(x) for x in out]


def _plan(tmp_path, knowledge=False, **change):
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    if not knowledge:
        plan["knowledge_files"], plan["knowledge_smoke"] = [], []
    plan.update(change)
    f = tmp_path / "plan.json"
    f.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    return str(f)


# ── post ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_post_sends_an_allow_listed_owner_call_and_reports_its_audit_events(hq, monkeypatch, owner_sql):
    _env(monkeypatch)
    rc, out = _run(hq, ["post", "/tenants", '{"tenant_id":"basht-internal","display_name":"باشت — تشغيل داخلي","sector":"internal"}'])
    assert rc == 0 and out[-1]["status"] == 200 and out[-1]["body"]["tenant_id"] == "basht-internal"
    events = out[-1]["audit_events"]
    assert [e["action"] for e in events] == ["tenant.create"] and isinstance(events[0]["seq"], int)
    # kill switch set and clear
    rc, out = _run(hq, ["post", "/kill-switch", '{"scope":"agent:ibdaa","active":true,"reason":"pilot hold"}'])
    assert rc == 0 and out[-1]["audit_events"][0]["action"] == "kill_switch.set" and out[-1]["audit_events"][0]["outcome"] == "on"
    rc, out = _run(hq, ["post", "/kill-switch", '{"scope":"agent:ibdaa","active":false}'])
    assert rc == 0 and owner_sql.execute("SELECT active FROM hq.kill_switch WHERE scope = 'agent:ibdaa'").fetchone()[0] is False
    # a refusal by the control plane is exit 3 and still reports its (refusal) audit event
    rc, out = _run(hq, ["post", "/tenants", '{"tenant_id":"basht-internal","display_name":"x"}'])
    assert rc == 3 and out[-1]["status"] == 409 and out[-1]["audit_events"][0]["outcome"].startswith("refused:")


def test_post_reads_from_a_file_and_reads_have_no_audit_lookup(hq, monkeypatch, tmp_path):
    _env(monkeypatch)
    body = tmp_path / "q.json"
    body.write_text("{}")
    log: list = []
    rc, out = _run(hq, ["post", "/quota/state", str(body)], log)
    assert rc == 0 and {p["pool_id"]: p["allowed"] for p in out[-1]["body"]["pools"]}["P3"] is False
    assert [x[1] for x in log] == ["/quota/state"] and "audit_events" not in out[-1]


@pytest.mark.parametrize("route,body,why", [
    ("/quota/configure", '{"pools":{"P3":{"allowed":true}}}', "route not on the owner allow-list"),   # would open the paid pool
    ("/knowledge/import", '{"label":"x","records":[]}', "route not on the owner allow-list"),
    ("/tasks/dispatch", '{"limit":1}', "route not on the owner allow-list"),                          # wakes agents
    ("/grants", '{}', "route not on the owner allow-list"),
    ("/kill-switch", '{"scope":"agent:mizan","active":true,"reason":"${{safwan-api.X}}"}', "unrendered template"),
    ("/tasks/delegate", '{"tenant_id":"basht-internal","title":"t","assignee":"mizan","brief":"${BRIEF}","idempotency_key":"k-12345678"}',
     "unrendered template"),
    ("/tasks/list", '{"session_key":"hook:hq:x"}', "the owner never sends session_key"),
    ("/agents/readiness", '{"agent_id":"mizan","readiness":"bogus"}', "body refused by the route's model"),
    ("/tenants/access", '{"agent_id":"mizan","tenant_id":"basht-internal","access":"draft","extra":1}', "body refused by the route's model"),
    ("/quota/state", '{"x":1}', "this route takes an empty body {}"),
    ("/tenants", '[1]', "body must be a JSON object"),
])
def test_post_refuses_before_signing(monkeypatch, route, body, why):
    _env(monkeypatch)
    sent, out = [], []
    rc = owner_call.main(["post", route, body], send=lambda *a: sent.append(a) or (200, b"{}"), out=out.append)
    assert rc == 2 and sent == [] and why in json.loads(out[-1])["error"]


def test_get_is_allow_listed_and_output_is_redacted(monkeypatch):
    _env(monkeypatch)
    sent, out = [], []
    assert owner_call.main(["get", "/tasks/dispatch"], send=lambda *a: sent.append(a) or (200, b"{}"), out=out.append) == 2
    assert sent == []
    reply = json.dumps({"agents": [], "session_key": "hook:hq:abc", "nested": {"hooks_token": "t", "x": SVC_SECRET}}).encode()
    assert owner_call.main(["get", "/agents"], send=lambda *a: (200, reply), out=out.append) == 0
    body = json.loads(out[-1])["body"]
    assert body["session_key"] == "[redacted]" and body["nested"] == {"hooks_token": "[redacted]", "x": "[redacted]"}
    big = owner_ops.bounded({"x": "y" * 10_000})
    assert big["truncated"] is True and len(big["head"]) == owner_ops.MAX_BODY_CHARS


def test_owner_ops_args_variable_selects_the_step(hq, monkeypatch):
    _env(monkeypatch)
    monkeypatch.setenv("OWNER_OPS_ARGS", "get /agents")
    out: list[str] = []
    assert owner_call.main([], send=_sender(hq), out=out.append) == 0
    assert any(a["agent_id"] == "mizan" for a in json.loads(out[-1])["body"]["agents"])


# ── pilot-bootstrap ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _state(owner_sql):
    return {
        "tenant": owner_sql.execute("SELECT display_name, sector FROM hq.tenants WHERE tenant_id = 'basht-internal'").fetchone(),
        "access": dict(owner_sql.execute("SELECT agent_id, access FROM hq.agent_tenant_access WHERE tenant_id = 'basht-internal'").fetchall()),
        "ready": dict(owner_sql.execute("SELECT agent_id, readiness FROM hq.agents WHERE agent_id IN ('mizan','rawaj','ibdaa')").fetchall()),
        "budgets": {(a, p): format(c.normalize(), "f") for a, p, c in owner_sql.execute(
            "SELECT agent_id, period, cap_usd FROM hq.budgets WHERE scope_kind = 'agent'").fetchall()},
    }


def test_pilot_bootstrap_applies_the_plan_idempotently_and_verifies(hq, monkeypatch, owner_sql, tmp_path):
    _env(monkeypatch)
    plan = _plan(tmp_path)
    rc, out = _run(hq, ["pilot-bootstrap", plan])
    assert rc == 0, out
    s = _state(owner_sql)
    assert s["tenant"] == ("باشت — تشغيل داخلي", "internal")
    assert s["access"] == {"mizan": "draft", "rawaj": "draft", "ibdaa": "draft"}
    assert s["ready"] == {"mizan": "restricted", "rawaj": "restricted", "ibdaa": "restricted"}
    assert s["budgets"] == {("mizan", "day"): "40", ("mizan", "month"): "300", ("rawaj", "day"): "25", ("rawaj", "month"): "200",
                            ("ibdaa", "day"): "15", ("ibdaa", "month"): "120"}
    checks = {x["check"]: x["result"] for x in out if "check" in x}
    assert checks["paid pool P3 locked (allowed=false)"] == "PASS" and checks["audit chains intact"] == "PASS"
    assert all(v == "PASS" for v in checks.values()) and len(checks) == 1 + 3 * 4 + 1 + 1
    assert {e["action"] for e in out[-1]["audit_events"]} == {"tenant.create", "tenant.access", "agent.readiness", "budget.set"}
    # a second run changes nothing but the (idempotent) access upserts
    log: list = []
    rc, out = _run(hq, ["pilot-bootstrap", plan], log)
    assert rc == 0 and _state(owner_sql) == s
    writes = [x[1] for x in log if x[1] in ("/tenants", "/agents/readiness", "/budgets", "/tenants/access") and x[0] == "POST"]
    assert writes == ["/tenants/access"] * 3
    assert sum(1 for x in out if x.get("skipped")) == 1 + 3 + 6


def test_pilot_bootstrap_imports_the_first_knowledge_files_and_smokes_them(hq, monkeypatch, owner_sql, tmp_path):
    _env(monkeypatch)
    monkeypatch.chdir(API)                     # the job's working directory: the API root (knowledge paths are relative to it)
    rc, out = _run(hq, ["pilot-bootstrap", _plan(tmp_path, knowledge=True)])
    assert rc == 0, [x for x in out if x.get("result") == "FAIL" or x.get("ok") is False]
    assert out[[i for i, x in enumerate(out) if "total" in x][0]]["total"]["inserted"] == 570
    assert all(x["result"] == "PASS" for x in out if x.get("check", "").startswith("knowledge search"))
    assert owner_sql.execute("SELECT count(*) FROM hq.knowledge_records WHERE status = 'approved'").fetchone()[0] == 570
    rc, out = _run(hq, ["import-knowledge", str(KNOWLEDGE)])                        # later: the whole set, in manifest order
    assert rc == 0 and out[-1]["total"] == {"batches": 9, "records": 1275, "inserted": 705, "unchanged": 570, "retired": 0}


def test_pilot_bootstrap_stops_at_the_first_unexpected_answer(hq, monkeypatch, owner_sql, tmp_path):
    _env(monkeypatch)
    ok(hq.owner(f"{P}/tenants", {"tenant_id": "basht-internal", "display_name": "something else"}))
    log: list = []
    rc, out = _run(hq, ["pilot-bootstrap", _plan(tmp_path)], log)
    assert rc == 3 and out[-2]["result"] == "FAIL" and out[-2]["detail"]["error"] == "tenant exists with different fields"
    assert [x for x in log if x[1] != "/audit/list" and x[0] == "POST"] == []       # nothing written


def test_pilot_bootstrap_fails_when_the_paid_pool_is_open(hq, monkeypatch, tmp_path):
    _env(monkeypatch)

    def open_p3(path, content):
        if path != "/quota/state":
            return content
        data = json.loads(content)
        for p in data["pools"]:
            p["allowed"] = True if p["pool_id"] == "P3" else p["allowed"]
        return json.dumps(data).encode()
    rc, out = _run(hq, ["pilot-bootstrap", _plan(tmp_path)], rewrite=open_p3)
    assert rc == 3 and {x["check"]: x["result"] for x in out if "check" in x}["paid pool P3 locked (allowed=false)"] == "FAIL"


@pytest.mark.parametrize("change", [
    {"agents": [{"agent_id": "mizan", "access": "write", "readiness": "restricted"}]},         # never write in the pilot
    {"agents": [{"agent_id": "mizan", "access": "draft", "readiness": "active"}]},             # never active
    {"agents": [{"agent_id": "mizan", "access": "draft", "readiness": "restricted", "budgets": {"day": "0"}}]},
    {"tenant": {"tenant_id": "basht-internal", "display_name": "${{ secret(8) }}"}},
    {"surprise": 1},
])
def test_pilot_plan_is_refused_before_anything_is_sent(monkeypatch, tmp_path, change):
    _env(monkeypatch)
    sent, out = [], []
    assert owner_call.main(["pilot-bootstrap", _plan(tmp_path, **change)], send=lambda *a: sent.append(a) or (200, b"{}"),
                           out=out.append) == 2
    assert sent == []


def test_pilot_bootstrap_dry_run_sends_nothing_and_needs_no_key(monkeypatch):
    for v in ("HQ_CP_URL", "SERVICE_AUTH_SECRET", "HQ_OWNER_ACCOUNT_ID", "OWNER_OPS_ARGS"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.chdir(API)
    out: list[str] = []
    assert owner_call.main(["pilot-bootstrap", "--dry-run", str(PLAN)], send=lambda *a: pytest.fail("sent"), out=out.append) == 0
    lines = [json.loads(x) for x in out]
    assert [x["would_send"] for x in lines if "would_send" in x] == ["POST /tenants"] + ["POST /tenants/access"] * 3 + \
        ["POST /agents/readiness"] * 3 + ["POST /budgets"] * 6
    assert [x["batch"] for x in lines if x.get("checked")] == ["first_mizan.json", "first_rawaj.json", "first_ibdaa.json"]


# ── kill-switch drill ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_kill_switch_drill_holds_the_dispatch_and_leaves_nothing_behind(hq, monkeypatch, owner_sql, tmp_path):
    _env(monkeypatch)
    assert _run(hq, ["pilot-bootstrap", _plan(tmp_path)])[0] == 0
    rc, out = _run(hq, ["kill-switch-drill", "ibdaa"])
    assert rc == 0, out
    checks = {x["check"]: x for x in out if "check" in x}
    assert checks["dispatch held by the kill switch"]["detail"]["reason"] == "gate:kill_switch_agent"
    assert checks["drill task never woken (its dispatch is cancelled)"]["result"] == "PASS"
    assert owner_sql.execute("SELECT active FROM hq.kill_switch WHERE scope = 'agent:ibdaa'").fetchone()[0] is False
    assert owner_sql.execute("SELECT t.state, d.status FROM hq.tasks t JOIN hq.task_dispatches d USING (tenant_id, task_id)"
                             " WHERE t.assignee = 'ibdaa'").fetchall() == [("cancelled", "cancelled")]
    assert owner_sql.execute("SELECT count(*) FROM hq.audit_events WHERE action = 'task.dispatch'").fetchone()[0] == 0   # never woken
    assert {"kill_switch.set", "task.delegate"} <= {e["action"] for e in out[-1]["audit_events"]}


def test_kill_switch_drill_never_clears_a_real_stop_and_skips_the_sweep_when_others_wait(hq, monkeypatch, owner_sql, tmp_path):
    _env(monkeypatch)
    assert _run(hq, ["pilot-bootstrap", _plan(tmp_path)])[0] == 0
    ok(hq.owner(f"{P}/kill-switch", {"scope": "agent:rawaj", "active": True, "reason": "real hold"}))
    rc, out = _run(hq, ["kill-switch-drill", "rawaj"])
    assert rc == 3 and owner_sql.execute("SELECT active FROM hq.kill_switch WHERE scope = 'agent:rawaj'").fetchone()[0] is True
    # another task is waiting: the drill does not sweep (it could wake that task) but still completes
    ok(hq.owner(f"{P}/tasks/delegate", {"tenant_id": "basht-internal", "assignee": "mizan", "title": "M-1", "brief": "b",
                                        "idempotency_key": "pilot-mizan-m1-" + uuid4().hex[:8]}))
    log: list = []
    rc, out = _run(hq, ["kill-switch-drill", "ibdaa"], log)
    assert rc == 0 and "/tasks/dispatch" not in [x[1] for x in log]
    assert any(x.get("step") == "dispatch.sweep" and x.get("skipped") for x in out)


# ── whoami-owner ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_whoami_owner_prints_the_single_account_and_never_guesses(hq_db, owner_sql, monkeypatch):
    monkeypatch.setenv("MIGRATION_DATABASE_URL", hq_db.owner_dsn)
    owner_sql.execute("TRUNCATE public.accounts CASCADE")

    def run():
        out: list[str] = []
        rc = owner_call.main(["whoami-owner"], out=out.append)
        assert hq_db.owner_dsn not in "".join(out) and len(out) == 1
        return rc, json.loads(out[0])

    assert run() == (3, {"ok": False, "rows": 0, "error": "expected exactly one account row: not guessing"})
    acct = owner_sql.execute("INSERT INTO public.accounts (display_name) VALUES ('owner') RETURNING id").fetchone()[0]
    assert run() == (0, {"ok": True, "rows": 1, "owner_account_id": str(acct)})
    owner_sql.execute("INSERT INTO public.accounts (display_name) VALUES ('second')")
    assert run()[0] == 3 and run()[1]["rows"] == 2
    owner_sql.execute("DELETE FROM public.accounts WHERE id <> %s", (acct,))
    owner_sql.execute("UPDATE public.accounts SET disabled_at = now()")
    assert run() == (3, {"ok": False, "rows": 1, "error": "the only account is disabled"})


@pytest.mark.parametrize("value", [None, "${{safwan-db-job.MIGRATION_DATABASE_URL}}"])
def test_whoami_owner_needs_the_owner_database_variable(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("MIGRATION_DATABASE_URL", value)
    out: list[str] = []
    assert owner_call.main(["whoami-owner"], out=out.append) == 2 and "not_configured" in out[0]


def test_whoami_owner_hides_connection_errors(monkeypatch):
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql://u:hunter2-secret@127.0.0.1:1/x")
    out: list[str] = []
    assert owner_call.main(["whoami-owner"], out=out.append) == 3
    assert out == [json.dumps({"ok": False, "error": "database_unavailable"})]


# ── knowledge files ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_committed_pilot_knowledge_files_are_valid_small_and_match_the_manifest():
    from app.hq.knowledge_import import MAX_RECORDS, leak_findings
    from app.hq.router import KnowledgeImportIn

    man = json.loads((KNOWLEDGE / "manifest.json").read_text(encoding="utf-8"))
    names = [f["file"] for f in man["files"]]
    assert sorted(p.name for p in KNOWLEDGE.iterdir()) == sorted(names + ["manifest.json"])
    total, keys = 0, set()
    for f in man["files"]:
        raw = (KNOWLEDGE / f["file"]).read_bytes()
        total += len(raw)
        assert len(raw) <= owner_call.MAX_BATCH_BYTES and hashlib.sha256(raw).hexdigest() == f["sha256"]
        batch = KnowledgeImportIn.model_validate(json.loads(raw))
        assert 1 <= len(batch.records) <= MAX_RECORDS
        recs = [r.model_dump() for r in batch.records]
        assert {r["sensitivity"] for r in recs} == {"public"} and {r["scope_kind"] for r in recs} == {"global"}
        assert leak_findings(recs, [{"tenant_id": "basht-internal", "display_name": "باشت — تشغيل داخلي"}], []) == []
        keys |= {r["seed_key"] for r in recs}
    assert total <= 3_000_000 and len(keys) == man["records"] == 1275
    # third parties' own texts are withheld from the public repo (imported later through the private path)
    withheld = man["withheld_from_public_repo"]
    assert sorted(withheld["sources"]) == ["daftra-api-docs", "snap-ad-policies"] and len(withheld["seed_keys"]) == 30
    assert not {k.split(":")[0] for k in keys} & set(withheld["sources"]) and not keys & set(withheld["seed_keys"])


def test_import_checks_every_file_before_sending_the_first(monkeypatch, tmp_path):
    _env(monkeypatch)
    d = tmp_path / "set"
    d.mkdir()
    for name in ("first_a.json", "first_b.json"):
        (d / name).write_bytes((KNOWLEDGE / "rest_ibdaa_01.json").read_bytes())
    good = hashlib.sha256((d / "first_a.json").read_bytes()).hexdigest()
    (d / "manifest.json").write_text(json.dumps({"files": [{"file": "first_a.json", "sha256": good},
                                                           {"file": "first_b.json", "sha256": "0" * 64}]}))
    sent, out = [], []
    assert owner_call.main(["import-knowledge", str(d)], send=lambda *a: sent.append(a) or (200, b"{}"), out=out.append) == 2
    assert sent == [] and json.loads(out[-1]) == {"ok": False, "batch": "first_b.json", "error": "sha256_differs_from_manifest"}
    # an explicit file is checked against its directory's manifest too; a bad record shape is refused locally
    assert owner_call.main(["import-knowledge", str(d / "first_b.json")], send=lambda *a: sent.append(a), out=out.append) == 2
    (tmp_path / "bad.json").write_text(json.dumps({"label": "x", "records": [{"seed_key": "a#b"}]}))
    assert owner_call.main(["import-knowledge", str(tmp_path / "bad.json")], send=lambda *a: sent.append(a), out=out.append) == 2
    (tmp_path / "big.json").write_bytes(b" " * (owner_call.MAX_BATCH_BYTES + 1))
    assert owner_call.main(["import-knowledge", str(tmp_path / "big.json")], send=lambda *a: sent.append(a), out=out.append) == 2
    assert sent == [] and "batch_too_large" in out[-1]


# ── kill-switch drill: transport failures at every step (Codex P2 on 1d9e541) ─────────────────────────────────────────────
def _flaky(hq, fail_at: int, *, persist: bool = False, deliver: bool = False):
    """Call number `fail_at` (1-based) raises URLError; with `persist` every later call too (the network is gone); with `deliver`
    the failing request first reaches the control plane (the answer is lost, as on a timeout)."""
    import urllib.error

    inner, n = _sender(hq), [0]

    def send(method, url, headers, body):
        n[0] += 1
        if n[0] == fail_at or (persist and n[0] > fail_at):
            if deliver and n[0] == fail_at:
                inner(method, url, headers, body)
            raise urllib.error.URLError("simulated transport failure")
        return inner(method, url, headers, body)
    return send, n


def _drill_state(owner_sql):
    switch = owner_sql.execute("SELECT active FROM hq.kill_switch WHERE scope = 'agent:ibdaa'").fetchone()
    # a task that is not cancelled is "live" (its pending dispatch could wake it once the switch is cleared); the dispatch row of a
    # cancelled task may stay `pending` until the next sweep, which then marks it cancelled without waking anyone
    live = owner_sql.execute("SELECT count(*) FROM hq.tasks WHERE assignee = 'ibdaa' AND state <> 'cancelled'").fetchone()[0]
    return (switch[0] if switch else False), live


def _drill(hq, send):
    out: list[str] = []
    rc = owner_call.main(["kill-switch-drill", "ibdaa"], send=send, out=out.append)
    return rc, [json.loads(x) for x in out]


def test_kill_switch_drill_counts_its_calls(hq, monkeypatch, tmp_path):
    _env(monkeypatch)
    assert _run(hq, ["pilot-bootstrap", _plan(tmp_path)])[0] == 0
    send, n = _flaky(hq, 10_000)
    assert _drill(hq, send)[0] == 0
    assert n[0] == 14            # audit head, 2 preflights, switch on, delegate, list, sweep, cancel, switch off, preflight, list,
    #                              sweep, get, audit list: the parametrisation below fails each one


@pytest.mark.parametrize("fail_at", range(1, 15))
def test_kill_switch_drill_never_abandons_a_live_drill_task_on_one_transport_failure(hq, monkeypatch, owner_sql, tmp_path, fail_at):
    _env(monkeypatch)
    assert _run(hq, ["pilot-bootstrap", _plan(tmp_path)])[0] == 0
    send, _ = _flaky(hq, fail_at)
    rc, out = _drill(hq, send)
    switch_on, live = _drill_state(owner_sql)
    assert live == 0, (fail_at, out)                       # the drill task is cancelled (or was never created)
    if fail_at == 14:                                      # only the closing audit read failed: the drill itself passed
        assert rc == 0 and out[-1]["audit_events"] is None
        return
    assert rc == 3 and out[-1]["ok"] is False, (fail_at, out)
    # the switch is cleared only by the drill's own successful step; otherwise it is LEFT ON and that is reported
    assert switch_on == ("kill_switch_left_on" in out[-1]), (fail_at, out)
    if switch_on:
        assert any("LEFT ON" in x.get("note", "") for x in out)


@pytest.mark.parametrize("fail_at", [6, 7, 8])
def test_kill_switch_drill_reports_when_the_network_is_gone(hq, monkeypatch, owner_sql, tmp_path, fail_at):
    """From the first post-delegation call on, nothing gets through: the cancel attempt fails too, so the task is still live, but
    the kill switch stays on (it cannot wake) and the output says exactly what to cancel before clearing it."""
    _env(monkeypatch)
    assert _run(hq, ["pilot-bootstrap", _plan(tmp_path)])[0] == 0
    send, _ = _flaky(hq, fail_at, persist=True)
    rc, out = _drill(hq, send)
    switch_on, live = _drill_state(owner_sql)
    assert rc == 3 and switch_on is True and live == 1 and out[-1]["kill_switch_left_on"] == "agent:ibdaa"
    checks = {x["check"]: x for x in out if "check" in x}
    assert checks["drill task cancelled after the abort"]["result"] == "FAIL"
    assert checks["drill task cancelled after the abort"]["detail"]["error"] == "unreachable_or_unreadable"
    assert any("NOT confirmed cancelled" in x.get("note", "") for x in out)


def test_kill_switch_drill_reports_a_delegation_whose_answer_was_lost(hq, monkeypatch, owner_sql, tmp_path):
    _env(monkeypatch)
    assert _run(hq, ["pilot-bootstrap", _plan(tmp_path)])[0] == 0
    send, _ = _flaky(hq, 5, deliver=True)                  # the delegation is created, its answer never arrives
    rc, out = _drill(hq, send)
    switch_on, live = _drill_state(owner_sql)
    assert rc == 3 and switch_on is True and live == 1     # held by the switch, which is never cleared in this case
    assert any(x.get("drill_delegation_unknown", "").startswith("pilot-drill-ibdaa-") for x in out)
    assert out[-1]["kill_switch_left_on"] == "agent:ibdaa"


# ── read-artifact (chunked read-only artifact reader) ──────────────────────────────────────────────────────────────────
class _StubClient:
    def __init__(self, status, data):
        self.status, self.data, self.calls = status, data, []

    def call(self, method, route, payload=None):
        self.calls.append((method, route, payload))
        return self.status, self.data


def test_read_artifact_prints_numbered_chunks_that_reassemble_to_the_hashed_content():
    text = ("عنوان\n" + "نص عربي طويل — « » \n" * 400)             # well over the 4000-char cap of `post`
    client, out = _StubClient(200, {"artifact": {"filename": "a.md", "version": 1}, "content": text}), []
    task = str(uuid4())
    assert owner_ops.read_artifact(client, "basht-internal", task, "a.md", "1", out.append) == 0
    assert client.calls == [("POST", "/artifacts/get", {"tenant_id": "basht-internal", "task_id": task, "filename": "a.md", "version": 1})]
    head, chunks = json.loads(out[0]), [json.loads(x) for x in out[1:]]
    assert head["chunks"] == len(chunks) > 1 and head["chars"] == len(text)
    assert all(len(c["text"]) <= owner_ops.ARTIFACT_CHUNK_CHARS and len(x) < 4000 for c, x in zip(chunks, out[1:]))
    joined = "".join(c["text"] for c in chunks)
    assert joined == text and hashlib.sha256(joined.encode()).hexdigest() == head["sha256"]
    assert [c["chunk"] for c in chunks] == list(range(len(chunks)))


@pytest.mark.parametrize("args", [
    ("Bad Tenant", "x", "a.md", None), ("basht-internal", str(uuid4()), "../etc/passwd", None),
    ("basht-internal", "not-a-uuid", "a.md", None), ("basht-internal", str(uuid4()), "a.md", "0"), ("basht-internal", str(uuid4()), "a.md", "x"),
])
def test_read_artifact_refuses_bad_arguments_before_any_call(args):
    client = _StubClient(200, {})
    with pytest.raises(owner_ops.OpsError):
        owner_ops.read_artifact(client, *args, [].append)
    assert client.calls == []


def test_read_artifact_reports_a_control_plane_refusal_and_never_prints_a_secret_bearing_text():
    out = []
    assert owner_ops.read_artifact(_StubClient(404, {"error": "artifact_not_found"}), "basht-internal", str(uuid4()), "a.md", None, out.append) == 3
    assert json.loads(out[0])["status"] == 404
    with pytest.raises(owner_ops.OpsError):
        owner_ops.read_artifact(_StubClient(200, {"content": "x " + SVC_SECRET}), "basht-internal", str(uuid4()), "a.md", None, [].append, SVC_SECRET)
