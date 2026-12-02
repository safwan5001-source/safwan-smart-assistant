"""CP tools (HQ track 0013): hq__grant_request, hq__artifact_put, hq__note_put (docs/hq/CP_TOOLS_DESIGN.md).

What is pinned here: tenant and task are derived from the live session binding and can never be named by a write body; a grant request
is only a PENDING row until the owner decides (nothing effective before, denial / expiry audited); artifacts are immutable, versioned,
hash-checked and readable only by the task's assignee and the owner; notes are append-only, tenant-scoped, partitioned by trust domain
(TD-A never sees TD-B's and the other way round) and never become knowledge; DLP runs before anything is stored; every role that must
be refused is refused (owner, main, overseers where they have no powers, broker, dispatcher, another tenant, an unbound session).
"""
import hashlib
import json
from uuid import uuid4

import psycopg
import pytest

from tests.hq_support import *  # noqa: F403
from tests.hq_support import P, agent_principal, as_principal, bind, code, new_task, ok, seed, start

@pytest.fixture(autouse=True)
def caps_enforced(hq_db):
    """Owner decision 2026-12-02 (D): every vocabulary row ships with caps_enforced = false, i.e. NOTHING is requestable. The tests of the
    request / approval flow simulate the day an executor enforces the caps (migration or owner SQL); the tests of the shipped state
    switch it off again (`disable_caps`)."""
    with psycopg.connect(hq_db.owner_dsn, autocommit=True) as c:
        c.execute("UPDATE hq.grantable_operations SET caps_enforced = true")


def disable_caps(owner_sql):
    owner_sql.execute("UPDATE hq.grantable_operations SET caps_enforced = false")


OP = "broker__daftra_propose_invoice"
REASON = "Need to draft the invoice for the quarterly VAT filing of this company"


def task_session(hq, agent="mizan", tenant="alpha", title="Work"):
    t = new_task(hq, tenant=tenant, assignee=agent, title=title)
    start(hq, t, tenant)
    return t, bind(hq, t)


def tree_session(hq, agent, parent=None, tenant="alpha", title="Tree task", kind=None):
    """A task (optionally a child of `parent`) assigned to `agent`, started and bound: (task, session key)."""
    body = {"tenant_id": tenant, "title": title, "idempotency_key": "k-" + uuid4().hex, "assignee": agent}
    if parent:
        body["parent_task_id"] = parent["task_id"]
    if kind:
        body["kind"] = kind
    t = ok(hq.owner(f"{P}/tasks", body))["task"]
    start(hq, t, tenant)
    return t, bind(hq, t)


def gr(hq, agent, key, ops=(OP,), reason=REASON, ttl=1800, idem=None, **kw):
    return hq.agent(agent, f"{P}/grants/requests", {"session_key": key, "operations": list(ops), "reason": reason, "ttl_seconds": ttl,
                                                    "idempotency_key": idem or "gr-" + uuid4().hex[:16], **kw}, auto_session=False)


def put_art(hq, agent, key, filename="report.md", media="text/markdown", content="# Findings\nall good\n", idem=None, **kw):
    return hq.agent(agent, f"{P}/artifacts/put", {"session_key": key, "filename": filename, "media_type": media, "content": content,
                                                  "idempotency_key": idem or "ar-" + uuid4().hex[:16], **kw}, auto_session=False)


def put_note(hq, agent, key, title="Reconciliation", content="the March bank file arrives late", idem=None, **kw):
    return hq.agent(agent, f"{P}/notes/put", {"session_key": key, "title": title, "content": content,
                                              "idempotency_key": idem or "nt-" + uuid4().hex[:16], **kw}, auto_session=False)


def refused(dsn, agent, sql, params=None):
    """Raw SQL as the runtime login acting as `agent`: it must be refused (each statement in its own transaction)."""
    with as_principal(dsn, agent_principal(agent)) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute(sql, params)


def audit_rows(owner_sql, action):
    return owner_sql.execute("SELECT outcome, params_digest, detail, tenant_id, task_id, agent_id FROM hq.audit_events WHERE action = %s"
                             " ORDER BY seq", (action,)).fetchall()


def count(owner_sql, table):
    return owner_sql.execute(f"SELECT count(*) FROM hq.{table}").fetchone()[0]


# ═══════════════════════════════════════ hq__grant_request ═══════════════════════════════════════════════════════════════════
def test_grant_request_is_pending_until_the_owner_approves_then_task_scoped(hq, owner_sql):
    seed(hq)
    task, key = task_session(hq)
    other, _ = task_session(hq, title="Another task")
    r = ok(gr(hq, "mizan", key))
    assert r["created"] is True and r["request"]["status"] == "pending" and r["request"]["task_id"] == task["task_id"]
    assert r["request"]["tenant_id"] == "alpha" and r["request"]["agent_id"] == "mizan" and r["request"]["operations"] == [OP]
    # nothing is effective: no hq.grants row, no active grant for the op
    assert count(owner_sql, "grants") == 0
    chk = {"agent_id": "mizan", "operation": OP, "session_key": key}
    assert ok(hq.agent("mizan", f"{P}/grants/check", chk, auto_session=False))["active"] is False
    # the owner sees it and decides; approval can only narrow
    pending = ok(hq.owner(f"{P}/grants/requests/list", {"status": "pending"}))["requests"]
    assert [x["request_id"] for x in pending] == [r["request"]["request_id"]]
    assert code(hq.owner(f"{P}/grants/requests/decide", {"request_id": r["request"]["request_id"], "decision": "approve",
                                                         "operations": ["broker__media_generate"]})) == "approved_operations_not_subset"
    assert code(hq.owner(f"{P}/grants/requests/decide", {"request_id": r["request"]["request_id"], "decision": "approve",
                                                         "ttl_seconds": 3600})) == "approved_ttl_out_of_range"      # asked 1800
    d = ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": r["request"]["request_id"], "decision": "approve", "ttl_seconds": 600,
                                                    "note": "ok for this task only"}))
    assert d["request"]["status"] == "approved" and d["request"]["approved_ttl_seconds"] == 600 and d["grant"]["grantor"] == "owner"
    assert d["grant"]["task_ids"] == [task["task_id"]] and d["grant"]["operations"] == [OP] and d["grant"]["grantee"] == "mizan"
    assert ok(hq.agent("mizan", f"{P}/grants/check", chk, auto_session=False))["active"] is True
    # task-scoped: not for any other task of the same agent
    other_key = bind(hq, other)
    assert ok(hq.agent("mizan", f"{P}/grants/check", {**chk, "session_key": other_key}, auto_session=False))["active"] is False
    # the agent reads the status of its OWN request, with the owner's identity masked
    mine = ok(hq.agent("mizan", f"{P}/grants/requests/list", {"session_key": key}, auto_session=False))["requests"]
    assert [(x["status"], x["decided_by"]) for x in mine] == [("approved", "owner")]
    assert [x[0] for x in audit_rows(owner_sql, "grant_request.create")] == ["pending"]
    assert [x[0] for x in audit_rows(owner_sql, "grant_request.decide")] == ["approved"]
    assert [x[0] for x in audit_rows(owner_sql, "grant.issue")] == ["ok"]


def test_denial_and_double_decision(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    rid = ok(gr(hq, "mizan", key))["request"]["request_id"]
    d = ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "deny", "note": "not now"}))
    assert d["request"]["status"] == "denied" and d["grant"] is None and count(owner_sql, "grants") == 0
    assert code(hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "approve"})) == "grant_request_not_pending"
    assert hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "deny", "operations": [OP]}).status_code == 422
    assert [x[0] for x in audit_rows(owner_sql, "grant_request.decide")] == ["denied"]
    assert code(hq.owner(f"{P}/grants/requests/decide", {"request_id": str(uuid4()), "decision": "deny"})) == "grant_request_not_found"


def test_expired_request_is_swept_audited_and_cannot_be_approved(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    rid = ok(gr(hq, "mizan", key))["request"]["request_id"]
    owner_sql.execute("SET session_replication_role = replica")        # only to move the clock (the guard would refuse the edit)
    owner_sql.execute("UPDATE hq.grant_requests SET requested_at = now() - interval '3 hours', expires_at = now() - interval '1 hour'")
    owner_sql.execute("SET session_replication_role = origin")
    mine = ok(hq.agent("mizan", f"{P}/grants/requests/list", {"session_key": key}, auto_session=False))["requests"]
    assert [x["status"] for x in mine] == ["expired"]
    assert code(hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "approve"})) == "grant_request_expired"
    ok(hq.owner(f"{P}/grants/requests/list", {}))                       # a second look never double-audits the expiry
    rows = audit_rows(owner_sql, "grant_request.expire")
    assert len(rows) == 1 and rows[0][0] == "expired" and rows[0][5] == "mizan" and count(owner_sql, "grants") == 0


def test_grant_request_validation_and_dlp(hq):
    seed(hq)
    _, key = task_session(hq)
    assert code(gr(hq, "mizan", key, ops=["hq__task_update"])) == "operation_not_grantable"             # outside the grant vocabulary
    assert code(gr(hq, "mizan", key, ops=["broker__media_*"])) == "operation_invalid"                    # never a wildcard
    assert code(gr(hq, "mizan", key, ops=["BROKER__X"])) == "operation_invalid"
    assert gr(hq, "mizan", key, ops=[]).status_code == 422 and gr(hq, "mizan", key, ops=[OP] * 9).status_code == 422
    assert gr(hq, "mizan", key, ttl=86401).status_code == 422 and gr(hq, "mizan", key, ttl=10).status_code == 422
    assert gr(hq, "mizan", key, reason="").status_code == 422
    assert gr(hq, "mizan", key, tenant_id="alpha").status_code == 422                                    # extra="forbid": no tenant field
    assert gr(hq, "mizan", key, task_id=str(uuid4())).status_code == 422
    assert gr(hq, "mizan", key, idem="short").status_code == 422
    assert code(gr(hq, "mizan", key, reason="use key AKIAABCDEFGHIJKLMNOP for it")) == "content_refused"
    assert code(gr(hq, "mizan", key, reason="invoice‮gnp.exe")) == "hidden_characters_refused"
    assert code(gr(hq, "mizan", key, reason="invoice for beta ltd")) == "content_refused"                # another tenant's identifier
    ok(gr(hq, "mizan", key, reason="  Draft   the invoice\n\tfor Q3  ", idem="norm-0001"))
    r = ok(hq.agent("mizan", f"{P}/grants/requests/list", {"session_key": key}, auto_session=False))["requests"]
    assert r[0]["reason"] == "Draft the invoice for Q3"                                                  # normalised


def test_grant_request_idempotency_and_limits(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    a = ok(gr(hq, "mizan", key, idem="idem-key-0001"))
    b = ok(gr(hq, "mizan", key, idem="idem-key-0001"))
    assert (a["created"], b["created"]) == (True, False) and a["request"]["request_id"] == b["request"]["request_id"]
    assert count(owner_sql, "grant_requests") == 1 and len(audit_rows(owner_sql, "grant_request.create")) == 1
    assert code(gr(hq, "mizan", key, idem="idem-key-0001", ttl=900)) == "idempotency_key_reused_with_different_request"
    assert code(gr(hq, "mizan", key, idem="idem-key-0001", ops=["broker__github_pr_open"])) == "idempotency_key_reused_with_different_request"
    _, key_b = task_session(hq, title="second task")                                                      # one key never spans two tasks
    assert code(gr(hq, "mizan", key_b, idem="idem-key-0001")) == "idempotency_key_reused_with_different_request"
    for i in range(4):                                                                                    # 5 pending is the cap
        ok(gr(hq, "mizan", key, idem=f"idem-fill-{i:04d}"))
    assert code(gr(hq, "mizan", key, idem="idem-over-0001")) == "grant_request_rate_limited"
    assert count(owner_sql, "grant_requests") == 5


def test_grant_request_authz_matrix(hq):
    seed(hq)
    _, key = task_session(hq)
    _, mkey = task_session(hq, agent="miyar")
    assert code(hq.owner(f"{P}/grants/requests", {"operations": [OP], "reason": REASON, "idempotency_key": "own-key-0001"})) == "agents_only"
    assert code(gr(hq, "main", key)) == "main_has_no_task_session"
    assert code(gr(hq, "miyar", mkey)) == "oversight_has_no_execution_powers"                             # overseers have none
    assert code(hq.agent("miyar", f"{P}/grants/requests/list", {"session_key": mkey}, auto_session=False)) == "oversight_has_no_execution_powers"
    assert code(hq.agent("main", f"{P}/grants/requests/list", {})) == "main_has_no_task_session"
    assert code(hq.agent("main", f"{P}/grants/requests/decide", {"request_id": str(uuid4()), "decision": "approve"})) == "owner_only"
    body = {"operations": [OP], "reason": REASON, "idempotency_key": "nokey-00001"}
    assert code(hq.agent("mizan", f"{P}/grants/requests", body, auto_session=False)) == "session_binding_required"
    assert code(gr(hq, "mimar", key)) == "session_not_bound"                                               # someone else's session key
    assert code(hq.broker("mizan", f"{P}/grants/requests", {**body, "session_key": key}, auto_session=False)) == "broker_route_forbidden"
    assert code(hq.dispatcher(f"{P}/grants/requests", {**body, "session_key": key})) == "dispatcher_route_forbidden"
    assert hq.agent("mizan", f"{P}/grants/requests/decide", {"request_id": str(uuid4()), "decision": "approve"}, auto_session=False).status_code == 403
    # an agent cannot read another agent's / scope's requests
    assert code(hq.agent("mizan", f"{P}/grants/requests/list", {"session_key": key, "agent_id": "mimar"}, auto_session=False)) == \
        "grant_requests_of_another_scope"
    assert code(hq.agent("mizan", f"{P}/grants/requests/list", {"session_key": key, "tenant_id": "beta"}, auto_session=False)) in \
        ("tenant_not_bound", "grant_requests_of_another_scope")


def test_requests_are_private_to_their_agent_and_a_finished_task_cannot_be_approved(hq, owner_sql, hq_db):
    seed(hq)
    t1, k1 = task_session(hq, "mizan")
    _, k2 = task_session(hq, "mimar")
    ok(gr(hq, "mizan", k1))
    assert ok(hq.agent("mimar", f"{P}/grants/requests/list", {"session_key": k2}, auto_session=False))["requests"] == []
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as c:                                   # RLS alone, raw SQL
        assert c.execute("SELECT count(*) FROM hq.grant_requests").fetchone()[0] == 0
    refused(hq_db.runtime_dsn, "mimar", "INSERT INTO hq.grant_requests (tenant_id, task_id, agent_id, operations, reason, ttl_seconds,"
            " idempotency_key, request_digest, expires_at) VALUES ('alpha', %s, 'mimar', ARRAY['x'], 'r', 60, 'abcdefgh', %s,"
            " now() + interval '1 hour')", (t1["task_id"], "a" * 64))
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as c:
        assert c.execute("SELECT count(*) FROM hq.grant_requests").fetchone()[0] == 1
        assert c.execute("UPDATE hq.grant_requests SET status = 'approved'").rowcount == 0                 # an agent never decides (RLS)
    rid = ok(hq.owner(f"{P}/grants/requests/list", {}))["requests"][0]["request_id"]
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t1["task_id"], "to_state": "done"}))
    assert code(hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "approve"})) == "task_no_longer_assigned_to_agent"
    assert count(owner_sql, "grants") == 0
    ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "deny"}))                    # denying is still possible
    with pytest.raises(psycopg.errors.Error):                                                              # a decided request is final (even for the owner)
        owner_sql.execute("UPDATE hq.grant_requests SET status = 'pending', decided_by = NULL, decided_at = NULL")


def test_grant_request_session_binding_is_live(hq):
    seed(hq)
    t, key = task_session(hq)
    bid = ok(hq.agent("mizan", f"{P}/sessions/binding", {"agent_id": "mizan", "session_key": key}, auto_session=False))["binding_id"]
    ok(hq.owner(f"{P}/sessions/unbind", {"binding_id": bid}))
    assert code(gr(hq, "mizan", key)) == "session_not_bound"


# ═══════════════════════════════════════ hq__artifact_put ════════════════════════════════════════════════════════════════════
def test_artifact_versions_hash_idempotency_and_readback(hq, owner_sql):
    seed(hq)
    t, key = task_session(hq)
    c1 = "# Findings\nall good\n"
    a = ok(put_art(hq, "mizan", key, content=c1, idem="art-key-00001"))
    assert a["created"] is True and a["artifact"]["version"] == 1 and a["artifact"]["sha256"] == hashlib.sha256(c1.encode()).hexdigest()
    assert a["artifact"]["task_id"] == t["task_id"] and a["artifact"]["tenant_id"] == "alpha" and a["artifact"]["size_bytes"] == len(c1)
    assert "content" not in a["artifact"]
    again = ok(put_art(hq, "mizan", key, content=c1, idem="art-key-00001"))
    assert again["created"] is False and again["artifact"]["artifact_id"] == a["artifact"]["artifact_id"]
    assert code(put_art(hq, "mizan", key, content="# other\n", idem="art-key-00001")) == "idempotency_key_reused_with_different_request"
    assert code(put_art(hq, "mizan", key, content=c1, filename="other.md", idem="art-key-00001")) == "idempotency_key_reused_with_different_request"
    v2 = ok(put_art(hq, "mizan", key, content="# Findings v2\n"))
    assert v2["artifact"]["version"] == 2
    ok(put_art(hq, "mizan", key, filename="data.csv", media="text/csv", content="a,b\n1,2\n"))
    latest = ok(hq.agent("mizan", f"{P}/artifacts/get", {"session_key": key, "filename": "report.md"}, auto_session=False))
    assert latest["artifact"]["version"] == 2 and latest["content"] == "# Findings v2\n" and latest["reference_data"] is True
    first = ok(hq.agent("mizan", f"{P}/artifacts/get", {"session_key": key, "filename": "report.md", "version": 1}, auto_session=False))
    assert first["content"] == c1
    lst = ok(hq.agent("mizan", f"{P}/artifacts/list", {"session_key": key}, auto_session=False))["artifacts"]
    assert [(x["filename"], x["version"]) for x in lst] == [("data.csv", 1), ("report.md", 2)]
    allv = ok(hq.agent("mizan", f"{P}/artifacts/list", {"session_key": key, "all_versions": True}, auto_session=False))["artifacts"]
    assert len(allv) == 3
    # the owner reads any task's artifacts by naming tenant + task
    own = ok(hq.owner(f"{P}/artifacts/get", {"tenant_id": "alpha", "task_id": t["task_id"], "filename": "report.md", "version": 1}))
    assert own["content"] == c1
    assert code(hq.agent("mizan", f"{P}/artifacts/get", {"session_key": key, "filename": "nope.md"}, auto_session=False)) == "artifact_not_found"
    # audit: the hash only, never the content
    rows = audit_rows(owner_sql, "artifact.put")
    assert len(rows) == 3 and rows[0][1] == a["artifact"]["sha256"] and "Findings" not in json.dumps([r[2] for r in rows])
    assert rows[0][2]["filename"] == "report.md" and rows[0][2]["version"] == 1


def test_artifact_filename_media_type_and_content_validation(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    for bad in ("../x.md", "a/b.md", "a\\b.md", "A.md", ".md", "x..md", "x.md.", "x y.md", "x.exe", "", "x" * 120 + ".md", "%2e%2e.md", "x\u0000.md"):
        r = put_art(hq, "mizan", key, filename=bad)
        assert r.status_code == 422, bad
    assert code(put_art(hq, "mizan", key, filename="page.html", media="text/html")) == "media_type_not_allowed"
    assert code(put_art(hq, "mizan", key, filename="x.svg", media="image/svg+xml")) == "media_type_not_allowed"
    assert code(put_art(hq, "mizan", key, filename="x.json", media="text/plain")) == "filename_invalid"       # extension must match the type
    assert code(put_art(hq, "mizan", key, filename="x.json", media="application/json", content="{not json")) == "artifact_invalid_json"
    ok(put_art(hq, "mizan", key, filename="x.json", media="application/json", content='{"a": [1, 2]}'))
    assert code(put_art(hq, "mizan", key, content="   \n")) == "content_empty"
    assert put_art(hq, "mizan", key, content="").status_code == 422
    assert code(put_art(hq, "mizan", key, content="a‮b")) == "hidden_characters_refused"
    assert code(put_art(hq, "mizan", key, content="a\u0000b")) == "hidden_characters_refused"
    assert code(put_art(hq, "mizan", key, content="a​b")) == "hidden_characters_refused"                 # zero-width space
    ok(put_art(hq, "mizan", key, filename="ar.txt", media="text/plain", content="مرحبا‌بالعالم\ttab\nline\r\n"))   # ZWNJ + Arabic are fine
    assert put_art(hq, "mizan", key, tenant_id="alpha").status_code == 422 and put_art(hq, "mizan", key, task_id=str(uuid4())).status_code == 422
    assert put_art(hq, "mizan", key, version=3).status_code == 422 and put_art(hq, "mizan", key, sha256="a" * 64).status_code == 422


def test_artifact_size_cap_is_in_bytes(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    big = "x" * (256 * 1024)
    assert ok(put_art(hq, "mizan", key, filename="big.txt", media="text/plain", content=big))["artifact"]["size_bytes"] == 256 * 1024
    r = put_art(hq, "mizan", key, filename="big2.txt", media="text/plain", content=big + "x")
    assert r.status_code == 413 and code(r) == "content_too_large"
    r = put_art(hq, "mizan", key, filename="big3.txt", media="text/plain", content="ب" * (128 * 1024 + 1))   # 2 bytes each: over in bytes, not in characters
    assert r.status_code == 413 and code(r) == "content_too_large"
    assert count(owner_sql, "artifacts") == 1


def relax_dlp(owner_sql):
    owner_sql.execute("UPDATE hq.limits SET value = 1000 WHERE name LIKE 'dlp_refusals_per_agent%'")


def test_artifact_dlp_nothing_is_stored_one_generic_refusal_and_nothing_echoed(hq, owner_sql):
    seed(hq)
    relax_dlp(owner_sql)
    _, key = task_session(hq)
    ok(hq.owner(f"{P}/knowledge/leak-markers", {"kind": "canary", "value": "CANARY-7Q9X-ZEBRA"}))
    secrets = ["-----BEGIN RSA PRIVATE KEY-----\nabc", "key AKIAABCDEFGHIJKLMNOP", "ghp_" + "a" * 36, "token: sk-ant-" + "b" * 30,
               "Authorization: Bearer " + "c" * 30, "postgres://user:hunter2xx@db.internal/x", "password = Sup3rSecretValue",
               "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk"]
    leaks = ["customer of beta ltd", "see CANARY-7Q9X-ZEBRA", "call 0551234567", "رقم الجوال +966 55 123 4567"]
    bodies = set()
    for t in secrets + leaks:
        r = put_art(hq, "mizan", key, content=t)
        assert (r.status_code, code(r)) == (422, "content_refused"), t
        assert t not in json.dumps(r.json()) and set(r.json()["detail"]) == {"code"}                           # no value, no findings, no kind
        bodies.add(r.content)
    assert len(bodies) == 1                                                                                    # byte-identical, whatever fired
    ok(put_art(hq, "mizan", key, content="The alpha office approved it."))                                      # its OWN tenant's name is fine
    assert count(owner_sql, "artifacts") == 1
    assert "refused.artifact_put" in {r[0] for r in owner_sql.execute("SELECT action FROM hq.audit_events").fetchall()}
    # the OWNER sees what fired (kind, agent, route), nobody else
    kinds = [(r["kind"], r["agent_id"], r["route"]) for r in ok(hq.owner(f"{P}/dlp/refusals/list", {}))["refusals"]]
    assert sorted(k for k, _, _ in kinds) == ["leak"] * len(leaks) + ["secret"] * len(secrets) and {a for _, a, _ in kinds} == {"mizan"}
    assert {rt for _, _, rt in kinds} == {"artifact_put"}
    assert [r["kind"] for r in ok(hq.owner(f"{P}/dlp/refusals/list", {"kind": "leak"}))["refusals"]] == ["leak"] * len(leaks)
    assert hq.agent("mizan", f"{P}/dlp/refusals/list", {}).status_code == 403


def test_refusals_are_throttled_before_scanning_and_the_owner_is_alerted(hq, owner_sql):
    """Review H: the leak refusal is a yes / no on 'is this another tenant's name', so it must be rate limited, generic, and visible."""
    seed(hq)
    _, key = task_session(hq)
    _, key2 = task_session(hq, "mimar")
    for i in range(10):                                                                                          # default: 10 per agent per hour
        assert code(put_note(hq, "mizan", key, content=f"guess {i}: the customer is beta ltd")) == "content_refused"
    r = put_note(hq, "mizan", key, content="a perfectly clean note")                                             # the gate runs BEFORE any scan
    assert (r.status_code, code(r)) == (429, "content_refusal_rate_limited")
    assert code(put_art(hq, "mizan", key, content="clean")) == "content_refusal_rate_limited"                   # every route of the agent
    assert code(gr(hq, "mizan", key)) == "content_refusal_rate_limited"
    ok(put_note(hq, "mimar", key2, content="another agent is not affected"))
    assert count(owner_sql, "notes") == 1
    alerts = owner_sql.execute("SELECT outcome, detail FROM hq.audit_events WHERE action = 'dlp.leak_alert'").fetchall()
    assert len(alerts) == 1 and alerts[0][0] == "probe_suspected" and alerts[0][1]["agent"] == "mizan" and alerts[0][1]["notify_owner"] is True
    # a clean write never counts, a refusal is a refusal whatever it hit: after the window the agent is served again
    owner_sql.execute("SET session_replication_role = replica")
    owner_sql.execute("UPDATE hq.dlp_refusals SET at = now() - interval '2 hours'")
    owner_sql.execute("SET session_replication_role = origin")
    ok(put_note(hq, "mizan", key, content="served again"))


def test_the_refusal_is_byte_identical_for_a_foreign_tenant_name_and_for_noise(hq, owner_sql):
    """Review (oracle): what a probe sees for 'beta' (a real tenant) must equal what it sees for any other refused content; and a
    name that is NOT a tenant is simply stored, so the only signal left is the throttled yes / no above."""
    seed(hq)
    relax_dlp(owner_sql)
    _, key = task_session(hq)
    foreign = put_art(hq, "mizan", key, content="the beta group")
    secret = put_art(hq, "mizan", key, content="key AKIAABCDEFGHIJKLMNOP")
    assert foreign.status_code == secret.status_code == 422 and foreign.content == secret.content
    assert foreign.headers.get("content-length") == secret.headers.get("content-length")
    ok(put_art(hq, "mizan", key, content="the gamma group"))                                                    # not a tenant: stored


@pytest.mark.parametrize("text", [
    "AKIA\u200dABCDEFGHIJKLMNOP",                   # ZWJ inside a key
    "al\u200cpha beta\u200cgroup",                 # ZWNJ splitting a foreign name between Latin letters
    "x\U000E0080y",                                 # unassigned tag-block code point (category Cn, default ignorable)
    "x\u2065y", "x\U000E0002y", "x\U000E01F0y",   # more Cn / default-ignorable
    "x\u200by", "x\u2060y", "x\ufe0fy", "x\u00ady", "x\u061cy",
])
def test_hidden_characters_are_refused_everywhere(hq, owner_sql, text):
    seed(hq)
    relax_dlp(owner_sql)
    _, key = task_session(hq)
    assert code(put_art(hq, "mizan", key, content=text)) == "hidden_characters_refused"
    assert code(put_note(hq, "mizan", key, content=text)) == "hidden_characters_refused"
    assert code(put_note(hq, "mizan", key, title=text)) == "hidden_characters_refused"
    assert code(gr(hq, "mizan", key, reason=text)) == "hidden_characters_refused"
    assert count(owner_sql, "artifacts") == count(owner_sql, "notes") == count(owner_sql, "grant_requests") == 0


@pytest.mark.parametrize("text", [
    "customer ｂｅｔａ ltd",                                  # full-width foreign tenant name
    "customer b\u0435ta ltd",                              # Cyrillic е
    "customer \u0432eta ltd",                              # Cyrillic в -> b
    "ＡＫＩＡABCDEFGHIJKLMNOP",                            # full-width AWS key
    "\u0410KIAABCDEFGHIJKLMNOP",                           # Cyrillic А (look-alike) + KIA...
    "see CANAR\u0423-7Q9X-ZEBRA",                          # Cyrillic У in a canary -> Y
    "call ٠٥٥١٢٣٤٥٦٧",                                      # Arabic-Indic digits: Saudi mobile shape
    "customer b\u0301eta ltd",                             # combining acute accent inside the name
])
def test_scans_see_through_look_alikes_and_folding(hq, owner_sql, text):
    seed(hq)
    relax_dlp(owner_sql)
    _, key = task_session(hq)
    ok(hq.owner(f"{P}/knowledge/leak-markers", {"kind": "canary", "value": "CANARY-7Q9X-ZEBRA"}))
    r = put_art(hq, "mizan", key, content=text)
    assert (r.status_code, code(r)) == (422, "content_refused"), text
    assert code(put_note(hq, "mizan", key, content=text)) == "content_refused"
    assert count(owner_sql, "artifacts") == count(owner_sql, "notes") == 0


def test_zwnj_zwj_stay_legal_between_arabic_letters_only(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    ok(put_note(hq, "mizan", key, title="ملاحظة", content="می\u200cخواهم و کتاب\u200cها"))                    # Persian ZWNJ between letters
    for bad in ("می\u200c", "\u200cمی", "می \u200c خواهم", "ab\u200dcd", "می\u200c\u200cخواهم"):
        assert code(put_note(hq, "mizan", key, content=bad)) == "hidden_characters_refused", bad


def test_artifacts_are_read_only_after_insert_and_hash_checked_by_the_database(hq, owner_sql, hq_db):
    seed(hq)
    t, key = task_session(hq)
    ok(put_art(hq, "mizan", key))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("UPDATE hq.artifacts SET content = 'x'")                                          # trigger, even for the superuser
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("DELETE FROM hq.artifacts")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner_sql.execute("TRUNCATE hq.artifacts")
    with pytest.raises(psycopg.errors.CheckViolation):                                                       # sha256 is recomputed by the database
        owner_sql.execute("INSERT INTO hq.artifacts (tenant_id, task_id, filename, version, media_type, size_bytes, sha256, content, agent_id,"
                          " gateway, idempotency_key) VALUES ('alpha', %s, 'forged.txt', 1, 'text/plain', 3, %s, 'abc', 'mizan', 'TD-A', 'forged-key-1')",
                          (t["task_id"], "0" * 64))
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as c:
        assert c.execute("SELECT count(*) FROM hq.artifacts").fetchone()[0] == 1
    for sql in ("UPDATE hq.artifacts SET content = 'x'", "DELETE FROM hq.artifacts",
                "INSERT INTO hq.artifacts (tenant_id, task_id, filename, version, media_type, size_bytes, sha256, content, agent_id, gateway,"
                " idempotency_key) SELECT tenant_id, task_id, 'z.txt', 9, media_type, size_bytes, sha256, content, agent_id, gateway,"
                " 'zzzzzzzz-9' FROM hq.artifacts"):
        refused(hq_db.runtime_dsn, "mizan", sql)
    # the definer function refuses a call whose binding is not live for THAT task (direct SQL, no API)
    refused(hq_db.runtime_dsn, "mizan", "SELECT * FROM hq.artifact_put('alpha', %s, 'q.txt', 'text/plain', 'abc', %s, 'direct-key-1', NULL)",
            (str(uuid4()), hashlib.sha256(b"abc").hexdigest()))


def test_artifact_tenant_task_isolation_and_authz(hq, owner_sql, hq_db):
    seed(hq)
    t1, k1 = task_session(hq, "mizan")
    t2, k2 = task_session(hq, "mimar")
    tb, kb = task_session(hq, "rawaj", tenant="beta")
    _, km = task_session(hq, "miyar")
    ok(put_art(hq, "mizan", k1))
    # another agent of the SAME tenant, another tenant's agent, an overseer: nothing (404, or 409 when they name the task)
    for agent, key in (("mimar", k2), ("rawaj", kb), ("miyar", km)):
        assert code(hq.agent(agent, f"{P}/artifacts/get", {"session_key": key, "filename": "report.md"}, auto_session=False)) == "artifact_not_found"
        assert hq.agent(agent, f"{P}/artifacts/list", {"session_key": key}, auto_session=False).json()["artifacts"] == []
        assert code(hq.agent(agent, f"{P}/artifacts/get", {"session_key": key, "filename": "report.md", "task_id": t1["task_id"]},
                             auto_session=False)) == "artifact_not_found"                                     # outside the scope = not there
    assert code(hq.agent("rawaj", f"{P}/artifacts/get", {"session_key": kb, "filename": "report.md", "tenant_id": "alpha"}, auto_session=False)) == "tenant_not_bound"
    for agent in ("mimar", "rawaj", "miyar"):                                                                  # raw SQL: RLS alone
        with as_principal(hq_db.runtime_dsn, agent_principal(agent)) as c:
            assert c.execute("SELECT count(*) FROM hq.artifacts").fetchone()[0] == 0
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:
        assert c.execute("SELECT count(*) FROM hq.artifacts").fetchone()[0] == 0
    # roles
    assert code(put_art(hq, "main", k1)) == "main_has_no_task_session"
    assert code(hq.owner(f"{P}/artifacts/put", {"filename": "x.md", "media_type": "text/markdown", "content": "x", "idempotency_key": "own-key-0001"})) == "agents_only"
    assert code(hq.broker("mizan", f"{P}/artifacts/get", {"session_key": k1, "filename": "report.md"}, auto_session=False)) == "broker_route_forbidden"
    assert code(hq.dispatcher(f"{P}/artifacts/put", {"session_key": k1, "filename": "x.md", "media_type": "text/markdown", "content": "x",
                                                     "idempotency_key": "dsp-key-0001"})) == "dispatcher_route_forbidden"
    assert code(hq.agent("mizan", f"{P}/artifacts/put", {"filename": "x.md", "media_type": "text/markdown", "content": "x",
                                                         "idempotency_key": "nos-key-0001"}, auto_session=False)) == "session_binding_required"
    assert code(put_art(hq, "mimar", k1)) == "session_not_bound"                                                # mizan's key is not mimar's
    assert code(hq.owner(f"{P}/artifacts/get", {"filename": "report.md"})) == "tenant_required"
    # an overseer writes in its OWN audit task (TD-B), and only that task's assignee reads it back
    tm = ok(hq.agent("miyar", f"{P}/sessions/binding", {"agent_id": "miyar", "session_key": km}, auto_session=False))
    ok(put_art(hq, "miyar", km, filename="evidence.md", content="# audit evidence\n"))
    assert ok(hq.agent("miyar", f"{P}/artifacts/get", {"session_key": km, "filename": "evidence.md"}, auto_session=False))["artifact"]["gateway"] == "TD-B"
    assert code(hq.agent("mizan", f"{P}/artifacts/get", {"session_key": k1, "filename": "evidence.md"}, auto_session=False)) == "artifact_not_found"
    assert tm["tenant_id"] == "alpha"


def test_artifact_limits_and_unbound_session(hq, owner_sql):
    seed(hq)
    t, key = task_session(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'artifact_puts_per_agent_per_hour'")
    ok(put_art(hq, "mizan", key, filename="a.txt", media="text/plain"))
    ok(put_art(hq, "mizan", key, filename="b.txt", media="text/plain"))
    r = put_art(hq, "mizan", key, filename="c.txt", media="text/plain")
    assert (r.status_code, code(r)) == (429, "artifact_rate_limited")
    again = put_art(hq, "mizan", key, filename="a.txt", media="text/plain", idem="art-replay-001")        # not a replay (new key): also limited
    assert again.status_code == 429
    owner_sql.execute("UPDATE hq.limits SET value = 1000 WHERE name = 'artifact_puts_per_agent_per_hour'")
    bid = ok(hq.agent("mizan", f"{P}/sessions/binding", {"agent_id": "mizan", "session_key": key}, auto_session=False))["binding_id"]
    ok(hq.owner(f"{P}/sessions/unbind", {"binding_id": bid}))
    assert code(put_art(hq, "mizan", key, filename="d.txt", media="text/plain")) == "session_not_bound"
    key2 = bind(hq, t)                                                                                       # re-bound: works again
    ok(put_art(hq, "mizan", key2, filename="d.txt", media="text/plain"))
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": "alpha", "task_id": t["task_id"], "to_state": "done"}))   # a finished task: no more writes
    assert code(put_art(hq, "mizan", key2, filename="e.txt", media="text/plain")) == "session_not_bound"


def test_artifact_per_task_quota(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    chunk = "y" * (256 * 1024)
    for i in range(32):                                                                                       # 32 x 256 KiB = 8 MiB
        ok(put_art(hq, "mizan", key, filename=f"f{i}.txt", media="text/plain", content=chunk))
    r = put_art(hq, "mizan", key, filename="over.txt", media="text/plain", content="z")
    assert (r.status_code, code(r)) == (413, "quota_exhausted")


# ═══════════════════════════════════════ hq__note_put ════════════════════════════════════════════════════════════════════════
def test_notes_follow_the_task_tree_not_the_tenant(hq, owner_sql, hq_db):
    """Owner decision 2026-12-02 (B): a note is readable by the task that wrote it, by tasks of the same parent / child chain bound to an
    agent allowed for them, and by the owner. Never by every agent of the tenant, never across trees, never across trust domains."""
    seed(hq)
    root, kr = tree_session(hq, "mizan", title="root")
    child, kc = tree_session(hq, "mimar", parent=root, title="child")
    sib, ks = tree_session(hq, "mizan", parent=root, title="sibling")
    other, ku = tree_session(hq, "mimar", title="another tree")
    tb, kb = task_session(hq, "rawaj", tenant="beta")
    audit_t, km = tree_session(hq, "miyar", title="audit", kind="evidence_request")
    for agent, key, title in (("mizan", kr, "root note"), ("mimar", kc, "child note"), ("mizan", ks, "sibling note"), ("mimar", ku, "other tree note"),
                              ("rawaj", kb, "beta note"), ("miyar", km, "audit note")):
        ok(put_note(hq, agent, key, title=title, content=f"content of {title}"))
    titles = lambda agent, key, **kw: sorted(n["title"] for n in ok(hq.agent(agent, f"{P}/notes/list", {"session_key": key, **kw}, auto_session=False))["notes"])  # noqa: E731
    assert titles("mizan", kr) == ["child note", "root note", "sibling note"]               # an ancestor reads its descendants' notes
    assert titles("mimar", kc) == ["child note", "root note"]                               # a child reads its ancestors', never a sibling's
    assert titles("mizan", ks) == ["root note", "sibling note"]
    assert titles("mimar", ku) == ["other tree note"]                                       # another tree of the SAME tenant: nothing of the first
    assert titles("rawaj", kb) == ["beta note"] and titles("miyar", km) == ["audit note"]    # other tenant / trust domain: only its own
    assert titles("mimar", kc, task_only=True) == ["child note"]
    note = ok(hq.agent("mimar", f"{P}/notes/list", {"session_key": kc}, auto_session=False))["notes"][0]
    assert note["content"].startswith("content of") and ok(hq.agent("mimar", f"{P}/notes/list", {"session_key": kc}, auto_session=False))["reference_data"] is True
    assert code(hq.agent("mimar", f"{P}/notes/list", {"session_key": kc, "tenant_id": "beta"}, auto_session=False)) == "tenant_not_bound"
    assert code(hq.agent("mimar", f"{P}/notes/list", {"session_key": kc, "gateway": "TD-B"}, auto_session=False)) == "gateway_filter_is_owner_only"
    # raw SQL: the same rules without the API predicates (RLS alone)
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as c:
        assert [r[0] for r in c.execute("SELECT title FROM hq.notes").fetchall()] == ["audit note"]
    with as_principal(hq_db.runtime_dsn, agent_principal("rawaj")) as c:
        assert [r[0] for r in c.execute("SELECT title FROM hq.notes").fetchall()] == ["beta note"]
    # the owner reads all, filterable
    allr = ok(hq.owner(f"{P}/notes/list", {"tenant_id": "alpha"}))["notes"]
    assert sorted(n["title"] for n in allr) == ["audit note", "child note", "other tree note", "root note", "sibling note"]
    assert [n["title"] for n in ok(hq.owner(f"{P}/notes/list", {"tenant_id": "alpha", "gateway": "TD-B"}))["notes"]] == ["audit note"]
    assert [n["title"] for n in ok(hq.owner(f"{P}/notes/list", {"tenant_id": "alpha", "task_id": root["task_id"]}))["notes"]] == ["root note"]
    assert code(hq.owner(f"{P}/notes/list", {})) == "tenant_required"
    # append-only
    for sql in ("UPDATE hq.notes SET content = 'x'", "DELETE FROM hq.notes", "TRUNCATE hq.notes"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            owner_sql.execute(sql)
    refused(hq_db.runtime_dsn, "mizan", "UPDATE hq.notes SET content = 'x'")
    refused(hq_db.runtime_dsn, "mizan", "INSERT INTO hq.notes (tenant_id, task_id, agent_id, gateway, title, content, size_bytes, sha256,"
            " idempotency_key) VALUES ('alpha', %s, 'mizan', 'TD-A', 't', 'c', 1, %s, 'rawinsert-1')",
            (root["task_id"], hashlib.sha256(b"c").hexdigest()))
    assert len(audit_rows(owner_sql, "note.put")) == 6 and all(r[1] and len(r[1]) == 64 for r in audit_rows(owner_sql, "note.put"))


def test_notes_visible_by_binding_only_in_raw_sql(hq, hq_db):
    """RLS keys on the principal's LIVE binding, which the API sets up per request; a raw connection of the same principal sees the notes of
    its bound tree only if it has bindings (it does here, bound by the control plane) and never those of other trees."""
    seed(hq)
    root, kr = tree_session(hq, "mizan", title="root")
    child, kc = tree_session(hq, "mimar", parent=root, title="child")
    other, ku = tree_session(hq, "mimar", title="other tree")
    ok(put_note(hq, "mizan", kr, title="root note"))
    ok(put_note(hq, "mimar", ku, title="other tree note"))
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as c:       # mimar is bound to `child` (root's descendant) AND `other`
        assert sorted(r[0] for r in c.execute("SELECT title FROM hq.notes").fetchall()) == ["other tree note", "root note"]
    ok(hq.owner(f"{P}/sessions/unbind", {"binding_id": ok(hq.agent("mimar", f"{P}/sessions/binding", {"agent_id": "mimar", "session_key": ku}, auto_session=False))["binding_id"]}))
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as c:       # the `other` binding is gone: its tree is no longer readable
        assert sorted(r[0] for r in c.execute("SELECT title FROM hq.notes").fetchall()) == ["root note"]
    with as_principal(hq_db.runtime_dsn, agent_principal("mizan")) as c:
        assert sorted(r[0] for r in c.execute("SELECT title FROM hq.notes").fetchall()) == ["root note"]      # never the other tree's
    with as_principal(hq_db.runtime_dsn, agent_principal("main")) as c:                                       # main has no binding
        assert c.execute("SELECT count(*) FROM hq.notes").fetchone()[0] == 0


def test_notes_never_become_knowledge_and_have_no_promotion_route(hq, owner_sql):
    seed(hq)
    _, k = task_session(hq, "mizan")
    before = count(owner_sql, "knowledge_records")
    ok(put_note(hq, "mizan", k, content="a lesson about VAT rounding"))
    assert count(owner_sql, "knowledge_records") == before
    assert ok(hq.agent("mizan", f"{P}/knowledge/search", {"session_key": k, "query": "VAT rounding"}, auto_session=False))["records"] == []
    for path in ("/notes/promote", "/notes/publish", "/notes/delete", "/notes/update"):
        assert hq.owner(f"{P}{path}", {"note_id": 1}).status_code in (404, 405)
    # the owner-approved route stays the only way: an agent PROPOSES (status proposed), the owner approves
    prop = ok(hq.agent("mizan", f"{P}/knowledge/propose", {"session_key": k, "scope_kind": "tenant", "domain": "accounting", "title": "VAT rounding",
                                                           "body": "round half up", "source": "task", "confidence": "medium",
                                                           "sensitivity": "internal"}, auto_session=False))
    assert prop["status"] == "proposed"


def test_note_validation_dlp_limits_and_retention(hq, owner_sql):
    seed(hq)
    t, key = task_session(hq)
    assert code(put_note(hq, "mizan", key, content="x" * (16 * 1024 + 1))) == "content_too_large"
    assert put_note(hq, "mizan", key, content="x" * (16 * 1024 + 1)).status_code == 413
    ok(put_note(hq, "mizan", key, content="x" * (16 * 1024), idem="note-max-0001"))
    assert code(put_note(hq, "mizan", key, content="  \n")) == "content_empty"
    assert put_note(hq, "mizan", key, title="").status_code == 422 and put_note(hq, "mizan", key, tenant_id="alpha").status_code == 422
    assert code(put_note(hq, "mizan", key, title="a‮b")) == "hidden_characters_refused"
    assert code(put_note(hq, "mizan", key, content="secret = abcdefghijklmnop")) == "content_refused"
    assert code(put_note(hq, "mizan", key, content="the customer is beta ltd")) == "content_refused"
    assert code(put_note(hq, "mizan", key, title="beta")) == "content_refused"
    assert code(put_note(hq, "main", key)) == "main_has_no_task_session"
    assert code(hq.owner(f"{P}/notes/put", {"title": "t", "content": "c", "idempotency_key": "own-key-0001"})) == "agents_only"
    assert code(hq.broker("mizan", f"{P}/notes/put", {"session_key": key, "title": "t", "content": "c", "idempotency_key": "brk-key-0001"},
                          auto_session=False)) == "broker_route_forbidden"
    assert count(owner_sql, "notes") == 1
    owner_sql.execute("UPDATE hq.limits SET value = 1 WHERE name = 'note_puts_per_agent_per_hour'")
    assert put_note(hq, "mizan", key).status_code == 429
    owner_sql.execute("UPDATE hq.limits SET value = 60 WHERE name = 'note_puts_per_agent_per_hour'")
    # retention: a 100-day-old note is no longer served to agents (the owner still sees it)
    old = "an old lesson"
    owner_sql.execute("SET session_replication_role = replica")
    owner_sql.execute("INSERT INTO hq.notes (tenant_id, task_id, agent_id, gateway, title, content, size_bytes, sha256, idempotency_key, created_at)"
                      " VALUES ('alpha', %s, 'mizan', 'TD-A', 'old', %s, %s, %s, 'old-note-0001', now() - interval '100 days')",
                      (t["task_id"], old, len(old), hashlib.sha256(old.encode()).hexdigest()))
    owner_sql.execute("SET session_replication_role = origin")
    titles = [n["title"] for n in ok(hq.agent("mizan", f"{P}/notes/list", {"session_key": key}, auto_session=False))["notes"]]
    assert "old" not in titles and "old" in [n["title"] for n in ok(hq.owner(f"{P}/notes/list", {"tenant_id": "alpha"}))["notes"]]


def test_note_pagination(hq):
    seed(hq)
    _, key = task_session(hq)
    for i in range(5):
        ok(put_note(hq, "mizan", key, title=f"n{i}", content=f"c{i}"))
    p1 = ok(hq.agent("mizan", f"{P}/notes/list", {"session_key": key, "limit": 2}, auto_session=False))
    assert [n["title"] for n in p1["notes"]] == ["n4", "n3"] and p1["more"] is True
    p2 = ok(hq.agent("mizan", f"{P}/notes/list", {"session_key": key, "limit": 2, "before_id": p1["next_before_id"]}, auto_session=False))
    assert [n["title"] for n in p2["notes"]] == ["n2", "n1"]
    assert hq.agent("mizan", f"{P}/notes/list", {"session_key": key, "limit": 51}, auto_session=False).status_code == 422


# ═══════════════════════════════════════ switch, rollback, units ═════════════════════════════════════════════════════════════
def test_flag_off_every_new_route_is_404(hq, monkeypatch):
    monkeypatch.setenv("HQ_CONTROL_PLANE_ENABLED", "0")
    for path in ("/grants/requests", "/grants/requests/list", "/grants/requests/decide", "/artifacts/put", "/artifacts/get", "/artifacts/list",
                 "/notes/put", "/notes/list", "/oversight/read-grants", "/oversight/read-grants/list", "/oversight/read-grants/revoke",
                 "/audit/oversight-read"):
        assert hq.owner(f"{P}{path}", {}).status_code == 404, path


def test_nothing_is_active_by_default(hq, owner_sql):
    for table in ("grant_requests", "artifacts", "notes", "oversight_read_grants", "oversight_read_uses"):
        assert count(owner_sql, table) == 0, table
    assert count(owner_sql, "grants") == 0


def test_manual_rollback_blocks_work_and_leave_the_rest_of_hq_intact(hq_db, tmp_path):
    """The documented ROLLBACK-BEGIN/END blocks of 0013..0018 (forward-fix aids; the runner's own rollback drops the whole track)."""
    import re

    from app.hq.migrate import HQ_MIGRATIONS_DIR

    dsn = hq_db.owner_dsn
    with psycopg.connect(dsn, autocommit=True) as c:
        for f in sorted(HQ_MIGRATIONS_DIR.glob("001[345678]_*.sql"), reverse=True):                       # 0018 first, then 0017 .. 0013
            block = re.search(r"-- ROLLBACK-BEGIN.*?\n(.*?)-- ROLLBACK-END", f.read_text(), re.S).group(1)
            sql = "\n".join(line[5:] if line.startswith("--   ") else "" for line in block.splitlines())
            c.execute(sql)
        left = [r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relnamespace = 'hq'::regnamespace AND relname IN"
                                        " ('grant_requests', 'artifacts', 'notes', 'oversight_read_grants', 'oversight_read_uses', 'dlp_refusals',"
                                        " 'grantable_operations')")]
        assert left == []
        assert c.execute("SELECT to_regclass('hq.oversight_scopes')").fetchone()[0] == "hq.oversight_scopes"      # 0015 rolled back
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'hq'::regnamespace AND proname IN ('oversight_read', 'artifact_put',"
                         " 'note_put', 'grant_request_create', 'has_live_binding', 'dlp_reference', 'ops_valid')").fetchone()[0] == 0
        assert c.execute("SELECT to_regclass('hq.tasks') IS NOT NULL AND to_regclass('hq.audit_events') IS NOT NULL").fetchone()[0]
        assert c.execute("SELECT count(*) FROM hq.schema_migrations").fetchone()[0] == 12
        from app.hq.migrate import migrate_hq
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'hq' AND table_name = 'task_dispatches'"
                         " AND column_name = 'wake_nonce'").fetchone()[0] == 0                                                   # 0017 rolled back
        assert c.execute("SELECT to_regclass('hq.top_level_caps')").fetchone()[0] is None                                       # 0018 rolled back
        assert migrate_hq(c) == ["0013", "0014", "0015", "0016", "0017", "0018"]                                                 # and they re-apply cleanly


def test_dlp_units():
    from app.hq import dlp

    assert dlp.hidden_characters("plain text\twith\nlines") == [] and dlp.hidden_characters("a\u200bb") == ["U+200B"]
    assert dlp.hidden_characters("نص\u200cعربي") == [] and dlp.hidden_characters("a\u200db") == ["U+200D"]
    assert dlp.hidden_characters("نص\u200d") == ["U+200D"] and dlp.hidden_characters("x\u2028y") == ["U+2028"]
    assert dlp.hidden_characters("x\ufeffy") == ["U+FEFF"] and dlp.hidden_characters("x\u00adx") == ["U+00AD"]
    assert dlp.hidden_characters("x\U000e0080y") == ["U+E0080"] and dlp.hidden_characters("x\u2065y") == ["U+2065"]   # Cn + default ignorable
    assert dlp.hidden_characters("x\u0378y") == ["U+0378"]                                                           # Cn, not ignorable
    assert dlp.clean_line("  a \n\t b ") == "a b" and dlp.clean_line("\ufb01le") == "file"
    assert dlp.secret_findings("nothing to see: tasks and risk-assessment-of-the-whole-supply-chain-process") == []
    assert dlp.secret_findings("\uff21\uff2b\uff29\uff21ABCDEFGHIJKLMNOP") == ["aws_access_key"]                   # NFKC folds full-width
    assert dlp.secret_findings("\u0410KIAABCDEFGHIJKLMNOP") == ["aws_access_key"]                                     # Cyrillic look-alike
    assert dlp.secret_findings("token_count = 12345678901234") == []
    assert dlp.detection_view("\uff42\u0435t\u0301a\u200b") == "beta" and dlp.detection_view("\u0660\u0665") == "05"
    assert dlp.detection_view("\u0623\u062d\u0645\u062f\u0640") == "\u0627\u062d\u0645\u062f"                      # alef + tatweel folded


def test_scanners_are_linear_on_adversarial_256k_input():
    """A 256 KiB artifact must not be able to burn CPU in the scanners (no catastrophic backtracking)."""
    import time

    from app.hq import dlp

    n = 256 * 1024
    ref = {"tenants": [{"tenant_id": f"t{i}x", "display_name": f"Company Number {i}"} for i in range(50)],
           "markers": [{"tenant_id": "t1x", "kind": "identifier", "value": f"ID{i}-123456"} for i in range(50)]}
    start = time.monotonic()
    for v in ("eyJ" * (n // 3), "sk-" * (n // 3), "a://b:" * (n // 6), "token=" * (n // 6), "-----BEGIN " * (n // 11), "1 " * (n // 2),
              "SA12 " * (n // 5), "\uff21" * n, "bearer " * (n // 7), "a." * (n // 2)):
        dlp.secret_findings(v)
        dlp.hidden_characters(v)
        dlp.leak_findings_for("t0x", {"content": v}, ref)
    assert time.monotonic() - start < 20            # ~4 s measured on a loaded 2-core box; quadratic behaviour would take minutes


# ═══════════════════════════ round 2 (independent review) ═══════════════════════════════════════════════════════════════════════
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from tests.hq_support import OWNER  # noqa: E402


def call(dsn, agent, sql, params=()):
    """One statement as `agent` in its own connection / transaction: ('ok', value) or ('err', sqlstate)."""
    try:
        with as_principal(dsn, agent_principal(agent)) as c:
            row = c.execute(sql, params).fetchone()
            return "ok", (row[0] if row else None)
    except psycopg.Error as exc:
        return "err", getattr(exc, "sqlstate", None) or type(exc).__name__


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


NOTE_SQL = "SELECT note_id FROM hq.note_put(%s, %s, %s, %s, %s, %s, NULL::uuid)"              # round 5 signature (share target last)
ART_SQL = "SELECT artifact_id FROM hq.artifact_put(%s, %s, %s, %s, %s, %s, %s, NULL::uuid)"
GR_SQL = "SELECT request_id FROM hq.grant_request_create(%s, %s, %s, %s, %s, %s, %s)"


# ── grant vocabulary in SQL (review L) ──────────────────────────────────────────────────────────────────────────────────────
def test_the_vocabulary_is_enforced_by_the_database_too(hq, hq_db, owner_sql):
    seed(hq)
    t, key = task_session(hq)
    d = hq_db.runtime_dsn
    assert call(d, "mizan", "SELECT hq.operation_grantable(%s)", ("broker__media_generate",)) == ("ok", True)
    assert call(d, "mizan", "SELECT hq.operation_grantable(%s)", ("broker__daftra_propose_invoice",)) == ("ok", True)
    for bad in ("hq__grant_decide", "broker__media", "broker__github_pr_open_all", "broker__media_*", "BROKER__MEDIA_X", ""):
        assert call(d, "mizan", "SELECT hq.operation_grantable(%s)", (bad,)) == ("ok", False), bad
    args = ("alpha", t["task_id"], ["hq__grant_decide"], "reason", 600, "direct-key-001", "a" * 64)
    assert call(d, "mizan", GR_SQL, args) == ("err", "HQ422")                                                       # the definer itself refuses
    assert call(d, "mizan", GR_SQL, (*args[:2], ["broker__media_generate"], *args[3:])) == ("ok", call(d, "mizan", GR_SQL, (*args[:2], ["broker__media_generate"], *args[3:]))[1])
    assert count(owner_sql, "grant_requests") == 1
    # the table is read-only for the runtime role: only a migration changes the vocabulary
    refused(d, "mizan", "INSERT INTO hq.grantable_operations (pattern, description) VALUES ('hq__grant_decide', 'x')")
    assert [r[0] for r in owner_sql.execute("SELECT pattern FROM hq.grantable_operations ORDER BY 1").fetchall()] == [
        "broker__daftra_propose*", "broker__github_branch_create", "broker__github_commit_files", "broker__github_pr_open", "broker__media_*"]


# ── approval caps (review L) ────────────────────────────────────────────────────────────────────────────────────────────────
def test_approval_carries_the_vocabulary_caps_unless_the_owner_states_others(hq):
    seed(hq)
    _, key = task_session(hq)
    r = ok(gr(hq, "mizan", key, ops=["broker__media_generate", "broker__github_pr_open"]))["request"]["request_id"]
    g = ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": r, "decision": "approve"}))["grant"]
    assert g["caps"] == {"max_uses": 3, "max_usd": 5}                                          # the most restrictive per key; nothing is {}
    r2 = ok(gr(hq, "mizan", key, ops=["broker__media_generate"], idem="caps-key-0002"))["request"]["request_id"]
    g2 = ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": r2, "decision": "approve", "caps": {"max_usd": 1, "max_uses": 2}}))["grant"]
    assert g2["caps"] == {"max_uses": 2, "max_usd": 1}                                         # the owner's explicit caps win
    r3 = ok(gr(hq, "mizan", key, ops=["broker__github_branch_create"], idem="caps-key-0003"))["request"]["request_id"]
    for bad in ({"Max": 1}, {"max_uses": -1}, {f"k{i}": i for i in range(9)}):
        r = hq.owner(f"{P}/grants/requests/decide", {"request_id": r3, "decision": "approve", "caps": bad})
        assert r.status_code == 422, bad
    assert hq.owner(f"{P}/grants/requests/decide", {"request_id": r3, "decision": "deny", "caps": {"max_uses": 1}}).status_code == 422
    assert ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": r3, "decision": "approve"}))["grant"]["caps"] == {"max_uses": 5}


# ── atomicity: the audit event and the data commit together (review M) ─────────────────────────────────────────────────────
def test_a_failing_audit_write_leaves_no_artifact_note_or_request(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    for action, send, table in (("artifact.put", lambda: put_art(hq, "mizan", key), "artifacts"),
                                ("note.put", lambda: put_note(hq, "mizan", key), "notes"),
                                ("grant_request.create", lambda: gr(hq, "mizan", key), "grant_requests")):
        owner_sql.execute(f"ALTER TABLE hq.audit_events ADD CONSTRAINT zz_block CHECK (action <> '{action}') NOT VALID")
        try:
            r = send()                                                                              # the audit insert fails -> everything rolls back
            assert (r.status_code, code(r)) == (409, "constraint_violation")
            assert count(owner_sql, table) == 0, action
        finally:
            owner_sql.execute("ALTER TABLE hq.audit_events DROP CONSTRAINT zz_block")
        assert send().status_code == 200 and count(owner_sql, table) == 1                          # and once the audit works, so does the write
        assert len(audit_rows(owner_sql, action)) == 1


def test_definers_called_directly_write_their_own_audit_event(hq, hq_db, owner_sql):
    seed(hq)
    t, key = task_session(hq)
    d = hq_db.runtime_dsn
    k, nid = call(d, "mizan", NOTE_SQL, ("alpha", t["task_id"], "direct", "body", sha("body"), "direct-note-01"))
    assert k == "ok"
    k, aid = call(d, "mizan", ART_SQL, ("alpha", t["task_id"], "d.txt", "text/plain", "abc", sha("abc"), "direct-art-001"))
    assert k == "ok"
    rows_ = {r[0]: r for r in owner_sql.execute("SELECT action, params_digest, detail, agent_id, tenant_id, gateway FROM hq.audit_events"
                                                  " WHERE action IN ('note.put', 'artifact.put')").fetchall()}
    assert rows_["note.put"][1:2] == (sha("body"),) and rows_["note.put"][3:] == ("mizan", "alpha", "TD-A") and "body" not in str(rows_["note.put"][2])
    assert rows_["artifact.put"][1] == sha("abc") and rows_["artifact.put"][2]["filename"] == "d.txt" and "abc" not in str(rows_["artifact.put"][2]["bytes"])
    # an idempotent replay through the definer writes no second event
    assert call(d, "mizan", NOTE_SQL, ("alpha", t["task_id"], "direct", "body", sha("body"), "direct-note-01")) == ("ok", nid)
    assert len(audit_rows(owner_sql, "note.put")) == 1
    # out-of-scope inputs straight at the definer: another task / tenant / unbound agent / wrong digest / oversize
    other, _ = task_session(hq, "mimar")
    assert call(d, "mizan", NOTE_SQL, ("alpha", other["task_id"], "x", "y", sha("y"), "direct-note-02"))[0] == "err"           # mimar's task
    assert call(d, "mizan", NOTE_SQL, ("beta", t["task_id"], "x", "y", sha("y"), "direct-note-03"))[0] == "err"               # wrong tenant
    assert call(d, "mizan", NOTE_SQL, ("alpha", t["task_id"], "x", "y", "0" * 64, "direct-note-04")) == ("err", "HQ422")      # digest mismatch
    assert call(d, "mizan", NOTE_SQL, ("alpha", t["task_id"], "x", "y" * 16385, sha("y" * 16385), "direct-note-05")) == ("err", "HQ413")
    assert call(d, "miyar", NOTE_SQL, ("alpha", t["task_id"], "x", "y", sha("y"), "direct-note-06"))[0] == "err"              # an overseer, not bound
    assert call(d, "main", NOTE_SQL, ("alpha", t["task_id"], "x", "y", sha("y"), "direct-note-07"))[0] == "err"
    assert count(owner_sql, "notes") == 1


def test_a_failing_approval_leaves_no_effective_grant(hq, owner_sql):
    """Review M: decide_request is ONE transaction: grant + request update + audit."""
    seed(hq)
    _, key = task_session(hq)
    rid = ok(gr(hq, "mizan", key))["request"]["request_id"]
    owner_sql.execute("ALTER TABLE hq.grant_requests ADD CONSTRAINT zz_block CHECK (status <> 'approved') NOT VALID")
    try:
        r = hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "approve"})
        assert r.status_code == 409 and code(r) == "constraint_violation"
        assert count(owner_sql, "grants") == 0 and owner_sql.execute("SELECT status FROM hq.grant_requests").fetchone()[0] == "pending"
        assert audit_rows(owner_sql, "grant_request.decide") == [] and audit_rows(owner_sql, "grant.issue") == []
    finally:
        owner_sql.execute("ALTER TABLE hq.grant_requests DROP CONSTRAINT zz_block")
    ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "approve"}))
    assert count(owner_sql, "grants") == 1


# ── refusals are attributed to the BOUND tenant (review M) ───────────────────────────────────────────────────────────────
def test_refusals_never_carry_a_tenant_the_caller_typed(hq, owner_sql):
    seed(hq)
    _, key = task_session(hq)
    ok(hq.owner(f"{P}/tenants", {"tenant_id": "victim-co", "display_name": "Victim"}))
    bodies = set()
    for typed in ("victim-co", "no-such-tenant", "beta"):
        for path in ("/notes/list", "/artifacts/list", "/artifacts/get", "/grants/requests/list"):
            body = {"session_key": key, "tenant_id": typed, **({"filename": "x.md"} if path == "/artifacts/get" else {})}
            r = hq.agent("mizan", f"{P}{path}", body, auto_session=False)
            assert r.status_code in (403, 409), (path, typed)
            bodies.add((path, r.content if typed != "beta" else None))
    for path in ("/notes/list", "/artifacts/list", "/artifacts/get", "/grants/requests/list"):               # byte-identical: real and invented names
        got = {b for p_, b in bodies if p_ == path and b is not None}
        assert len(got) == 1, path
    tenants = {r[0] for r in owner_sql.execute("SELECT DISTINCT tenant_id FROM hq.audit_events WHERE action LIKE 'refused.%'").fetchall()}
    assert tenants <= {"alpha", None}                                                                      # never victim-co / beta / a made-up id
    # the same through the shared scope resolver of the pre-existing routes
    r = hq.agent("mizan", f"{P}/tasks/get", {"session_key": key, "tenant_id": "victim-co"}, auto_session=False)
    assert code(r) == "tenant_not_bound"
    assert {r[0] for r in owner_sql.execute("SELECT DISTINCT tenant_id FROM hq.audit_events WHERE action LIKE 'refused.%'").fetchall()} <= {"alpha", None}


# ── quotas and concurrency (review M / L) ────────────────────────────────────────────────────────────────────────────────
def test_note_quota_counts_only_the_served_window_and_never_locks_the_tenant_out(hq, owner_sql):
    seed(hq)
    t, key = task_session(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 3 WHERE name = 'notes_per_tenant_gateway_max'")
    owner_sql.execute("SET session_replication_role = replica")
    for i in range(5):                                                                                       # five OLD notes (> 90 days): outside the window
        owner_sql.execute("INSERT INTO hq.notes (tenant_id, task_id, agent_id, gateway, title, content, size_bytes, sha256, idempotency_key, created_at)"
                          " VALUES ('alpha', %s, 'mizan', 'TD-A', 'old', 'old', 3, %s, %s, now() - interval '120 days')",
                          (t["task_id"], sha("old"), f"old-note-{i:04d}"))
    owner_sql.execute("SET session_replication_role = origin")
    for i in range(3):
        ok(put_note(hq, "mizan", key, content=f"fresh {i}"))
    r = put_note(hq, "mizan", key, content="one too many")
    assert (r.status_code, code(r)) == (413, "quota_exhausted")
    owner_sql.execute("SET session_replication_role = replica")                                              # the window moves: the old ones never counted,
    owner_sql.execute("UPDATE hq.notes SET created_at = now() - interval '100 days' WHERE content = 'fresh 0'")   # ... and an aged-out one frees a slot
    owner_sql.execute("SET session_replication_role = origin")
    ok(put_note(hq, "mizan", key, content="served again"))


def test_one_agent_cannot_use_up_the_tenant_note_quota(hq, owner_sql):
    seed(hq)
    _, k1 = task_session(hq, "mizan")
    _, k2 = task_session(hq, "mimar")
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'notes_per_agent_tenant_max'")
    ok(put_note(hq, "mizan", k1, content="a1"))
    ok(put_note(hq, "mizan", k1, content="a2"))
    assert code(put_note(hq, "mizan", k1, content="a3")) == "quota_exhausted"
    ok(put_note(hq, "mimar", k2, content="b1"))                                                              # the other agent still can


def test_note_quota_is_exact_under_concurrent_agents(hq, hq_db, owner_sql):
    seed(hq)
    t1, _ = task_session(hq, "mizan")
    t2, _ = task_session(hq, "mimar")
    owner_sql.execute("UPDATE hq.limits SET value = 3 WHERE name = 'notes_per_tenant_gateway_max'")
    jobs = [("mizan", t1["task_id"], i) for i in range(5)] + [("mimar", t2["task_id"], i) for i in range(5)]
    with ThreadPoolExecutor(10) as ex:
        res = list(ex.map(lambda j: call(hq_db.runtime_dsn, j[0], NOTE_SQL, ("alpha", j[1], "t", f"c{j[0]}{j[2]}", sha(f"c{j[0]}{j[2]}"),
                                                                              f"conc-{j[0]}-{j[2]:04d}")), jobs))
    assert [k for k, _ in res].count("ok") == 3 and {v for k, v in res if k == "err"} == {"HQ413"}
    assert count(owner_sql, "notes") == 3


def test_task_artifact_bytes_quota_is_exact_under_concurrency(hq, hq_db, owner_sql):
    seed(hq)
    t, _ = task_session(hq)
    owner_sql.execute("UPDATE hq.limits SET value = 600000 WHERE name = 'artifact_task_bytes_max'")
    owner_sql.execute("UPDATE hq.limits SET value = 1000 WHERE name = 'artifact_puts_per_agent_per_hour'")
    bodies = [chr(97 + i) * 262144 for i in range(6)]
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(lambda i: call(hq_db.runtime_dsn, "mizan", ART_SQL, ("alpha", t["task_id"], f"f{i}.txt", "text/plain", bodies[i], sha(bodies[i]),
                                                                              f"conc-art-{i:04d}")), range(6)))
    assert [k for k, _ in res].count("ok") == 2 and {v for k, v in res if k == "err"} == {"HQ413"}              # 2 x 262144 <= 600000 < 3 x
    assert owner_sql.execute("SELECT sum(size_bytes) FROM hq.artifacts").fetchone()[0] == 524288


def test_a_write_in_flight_holds_the_binding_so_an_unbind_waits(hq, hq_db, owner_sql):
    """Review L (TOCTOU on the binding): the write definers lock the binding / task rows FOR SHARE until commit."""
    seed(hq)
    t, key = task_session(hq)
    bid = ok(hq.agent("mizan", f"{P}/sessions/binding", {"agent_id": "mizan", "session_key": key}, auto_session=False))["binding_id"]
    done: dict[str, float] = {}

    def unbinder():
        with as_principal(hq_db.runtime_dsn, OWNER) as c:
            c.execute("SELECT hq.unbind_session(%s)", (bid,))
        done["unbound"] = time.monotonic()

    from app.hq.db import hq_transaction
    a = psycopg.connect(hq_db.runtime_dsn, autocommit=True)
    try:
        with hq_transaction(a, agent_principal("mizan")):
            a.execute(NOTE_SQL, ("alpha", t["task_id"], "inflight", "body", sha("body"), "inflight-0001")).fetchone()
            th = threading.Thread(target=unbinder)
            th.start()
            time.sleep(0.8)
            assert "unbound" not in done and th.is_alive()                                                    # blocked behind the write
            done["write_committed"] = time.monotonic()
        th.join(10)
    finally:
        a.close()
    assert done["unbound"] > done["write_committed"] and count(owner_sql, "notes") == 1
    assert call(hq_db.runtime_dsn, "mizan", NOTE_SQL, ("alpha", t["task_id"], "late", "b", sha("b"), "inflight-0002"))[0] == "err"   # now unbound


def test_grant_requests_have_a_per_tenant_limit(hq, owner_sql):
    seed(hq, access={("mizan", "alpha"): "write", ("mizan", "beta"): "write", ("main", "alpha"): "write", ("main", "beta"): "write"})
    _, ka = task_session(hq, "mizan", "alpha")
    _, kb = task_session(hq, "mizan", "beta")
    owner_sql.execute("UPDATE hq.limits SET value = 2 WHERE name = 'grant_requests_per_agent_tenant_per_hour'")
    ok(gr(hq, "mizan", ka, idem="tenant-lim-0001"))
    ok(gr(hq, "mizan", ka, idem="tenant-lim-0002"))
    assert code(gr(hq, "mizan", ka, idem="tenant-lim-0003")) == "grant_request_rate_limited"
    ok(gr(hq, "mizan", kb, idem="tenant-lim-0004"))                                                          # one noisy tenant does not use up the others


def test_parallel_probes_cannot_all_pass_the_refusal_gate(hq, owner_sql):
    """The gate holds a per-agent lock until the request's transaction ends and the refusal is committed (own connection) before the
    answer: 14 parallel probes get exactly 10 answers of 'refused' and 4 x 429, never 14 answers."""
    seed(hq)
    _, key = task_session(hq)
    with ThreadPoolExecutor(14) as ex:
        res = list(ex.map(lambda i: put_note(hq, "mizan", key, content=f"probe {i}: the customer is beta ltd"), range(14)))
    codes = sorted((r.status_code, r.json()["detail"]["code"]) for r in res)
    assert codes == [(422, "content_refused")] * 10 + [(429, "content_refusal_rate_limited")] * 4
    assert owner_sql.execute("SELECT count(*) FROM hq.dlp_refusals WHERE kind = 'leak'").fetchone()[0] == 10


# ═══════════════════════════ round 3 (owner decisions 2026-12-02) ═══════════════════════════════════════════════════════════════
# ── (B) artifacts follow the task tree, refusals leak nothing ───────────────────────────────────────────────────────────────
def test_artifacts_follow_the_task_tree_and_out_of_scope_looks_like_not_there(hq, owner_sql, hq_db):
    seed(hq)
    root, kr = tree_session(hq, "mizan", title="root")
    child, kc = tree_session(hq, "mimar", parent=root, title="child")
    sib, ks = tree_session(hq, "mizan", parent=root, title="sibling")
    other, ku = tree_session(hq, "mimar", title="another tree")
    audit_t, km = tree_session(hq, "miyar", title="audit", kind="evidence_request")
    ok(put_art(hq, "mizan", kr, content="root report"))
    ok(put_art(hq, "mimar", kc, filename="child.md", content="child report"))
    get = lambda agent, key, **b: hq.agent(agent, f"{P}/artifacts/get", {"session_key": key, **b}, auto_session=False)   # noqa: E731
    lst = lambda agent, key, **b: hq.agent(agent, f"{P}/artifacts/list", {"session_key": key, **b}, auto_session=False)  # noqa: E731
    # in the chain: the child reads its ancestor's artifact, the ancestor reads its descendant's
    assert ok(get("mimar", kc, filename="report.md", task_id=root["task_id"]))["content"] == "root report"
    assert ok(get("mizan", kr, filename="child.md", task_id=child["task_id"]))["content"] == "child report"
    assert [a["filename"] for a in ok(lst("mimar", kc, task_id=root["task_id"]))["artifacts"]] == ["report.md"]
    assert [a["filename"] for a in ok(lst("mimar", kc))["artifacts"]] == ["child.md"]                              # default = its own task
    # out of scope (sibling, another tree, another trust domain, a non-existent task, a non-existent file): ONE answer
    miss = get("mimar", kc, filename="nope.md", task_id=root["task_id"])
    assert (miss.status_code, code(miss)) == (404, "artifact_not_found")
    for agent, key, target in (("mizan", ks, child["task_id"]), ("mimar", ku, root["task_id"]), ("miyar", km, root["task_id"]),
                               ("mimar", kc, str(uuid4())), ("mimar", ku, child["task_id"])):
        r = get(agent, key, filename="report.md" if target != child["task_id"] else "child.md", task_id=target)
        assert (r.status_code, r.content) == (404, miss.content), (agent, target)
        assert get(agent, key, filename="nope.md", task_id=target).content == miss.content
        assert ok(lst(agent, key, task_id=target))["artifacts"] == []
    empty = lst("mimar", ku, task_id=root["task_id"])
    assert empty.json() == lst("mimar", ku, task_id=str(uuid4())).json() == {"artifacts": []}                      # no relation / no existence signal
    # raw SQL: RLS alone
    with as_principal(hq_db.runtime_dsn, agent_principal("miyar")) as c:
        assert c.execute("SELECT count(*) FROM hq.artifacts").fetchone()[0] == 0
    with as_principal(hq_db.runtime_dsn, agent_principal("mimar")) as c:                                           # bound to child AND another tree
        assert sorted(r[0] for r in c.execute("SELECT filename FROM hq.artifacts").fetchall()) == ["child.md", "report.md"]
    ok(hq.owner(f"{P}/artifacts/get", {"tenant_id": "alpha", "task_id": root["task_id"], "filename": "report.md"}))
    assert owner_sql.execute("SELECT count(*) FROM hq.artifacts").fetchone()[0] == 2


# ── (D) nothing is grantable on caps that nothing enforces ──────────────────────────────────────────────────────────────────
def test_shipped_vocabulary_grants_nothing_and_the_owner_cannot_issue_it_either(hq, hq_db, owner_sql):
    seed(hq)
    t, key = task_session(hq)
    rid = ok(gr(hq, "mizan", key))["request"]["request_id"]                      # requested while an executor "enforced" the caps ...
    disable_caps(owner_sql)                                                      # ... and the shipped state: caps_enforced = false everywhere
    assert owner_sql.execute("SELECT count(*) FROM hq.grantable_operations WHERE caps_enforced").fetchone()[0] == 0
    for op in (OP, "broker__github_pr_open", "broker__github_branch_create", "broker__github_commit_files", "broker__media_generate"):
        r = gr(hq, "mizan", key, ops=[op], idem="off-" + uuid4().hex[:10])
        assert (r.status_code, code(r)) == (422, "operation_caps_not_enforced"), op                                  # clear code, nothing stored
    assert code(gr(hq, "mizan", key, ops=["hq__task_update"])) == "operation_not_grantable"                          # outside the vocabulary: another code
    args = ("alpha", t["task_id"], [OP], "reason", 600, "direct-key-009", "a" * 64)
    assert call(hq_db.runtime_dsn, "mizan", GR_SQL, args) == ("err", "HQ422")                                        # the database itself refuses
    assert call(hq_db.runtime_dsn, "mizan", "SELECT hq.operation_enabled(%s)", (OP,)) == ("ok", False)
    assert call(hq_db.runtime_dsn, "mizan", "SELECT hq.operation_grantable(%s)", (OP,)) == ("ok", True)
    # the owner's decide route refuses to issue it, and nothing is left behind
    r = hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "approve"})
    assert (r.status_code, code(r)) == (422, "operation_caps_not_enforced")
    assert count(owner_sql, "grants") == 0 and owner_sql.execute("SELECT status FROM hq.grant_requests").fetchone()[0] == "pending"
    ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": rid, "decision": "deny"}))                              # denying stays possible
    # how an operation is enabled: owner SQL / migration once its executor enforces the caps; only then it is requestable and approvable
    owner_sql.execute("UPDATE hq.grantable_operations SET caps_enforced = true WHERE pattern = 'broker__github_pr_open'")
    assert code(gr(hq, "mizan", key, ops=[OP], idem="off-again-01")) == "operation_caps_not_enforced"
    rid2 = ok(gr(hq, "mizan", key, ops=["broker__github_pr_open"], idem="on-pr-open-01"))["request"]["request_id"]
    g = ok(hq.owner(f"{P}/grants/requests/decide", {"request_id": rid2, "decision": "approve"}))["grant"]
    assert g["operations"] == ["broker__github_pr_open"] and g["caps"] == {"max_uses": 3}
    # the runtime role cannot flip it
    refused(hq_db.runtime_dsn, "mizan", "UPDATE hq.grantable_operations SET caps_enforced = true")
    # the vocabulary route tells everybody what is enabled
    v = {o["pattern"]: o for o in ok(hq.agent("mizan", f"{P}/grants/vocabulary/list", {}, auto_session=False))["operations"]}
    assert v["broker__github_pr_open"]["enabled"] is True and v["broker__media_*"]["enabled"] is False and v["broker__media_*"]["caps_enforced"] is False
    assert len(ok(hq.owner(f"{P}/grants/vocabulary/list", {}))["operations"]) == 5
    assert code(hq.broker("mizan", f"{P}/grants/vocabulary/list", {}, auto_session=False)) == "broker_route_forbidden"


def test_the_migration_seeds_every_operation_disabled(hq_db, owner_sql):
    """Straight from the migration (before the autouse fixture of this module flips them): all five rows are caps_enforced = false."""
    from app.hq.migrate import HQ_MIGRATIONS_DIR

    sql = next(HQ_MIGRATIONS_DIR.glob("0013_*.sql")).read_text()
    seeds = sql[sql.index("INSERT INTO hq.grantable_operations"):sql.index("ON CONFLICT (pattern) DO NOTHING")]
    assert seeds.count("false)") == 5 and "true)" not in seeds


# ═══════════════════════════ round 4 (independent review of round 3) ════════════════════════════════════════════════════════════
def test_post_grants_cannot_issue_an_operation_whose_caps_are_not_enforced(hq, hq_db, owner_sql):
    """(D) Owner decision 12 reversed: POST /grants (owner AND main) was a way around the vocabulary gate (the reviewer's probe: main
    granted broker__media_generate with caps {"max_usd": 999999} and preflight answered allow). The database refuses the grant row."""
    seed(hq)
    disable_caps(owner_sql)
    t, key = task_session(hq)
    body = lambda ops, **kw: {"tenant_id": "alpha", "grantee": "mizan", "operations": ops, "ttl_seconds": 3600, **kw}
    for ops in (["broker__media_generate"], [OP], ["broker__github_pr_open"], ["broker__media_*"], ["broker__*"], ["broker__github_*"],
                ["hq__task_update", "broker__media_generate"]):
        for who in ("owner", "main"):
            r = hq.owner(f"{P}/grants", body(ops)) if who == "owner" else \
                hq.agent("main", f"{P}/grants", body(ops, caps={"max_usd": 999999}), auto_session=False)
            assert (r.status_code, code(r)) == (422, "operation_caps_not_enforced"), (who, ops)
    assert count(owner_sql, "grants") == 0
    # plain tool allowances (outside the vocabulary) keep working, for both
    ok(hq.owner(f"{P}/grants", body(["hq__task_update"])))
    ok(hq.agent("main", f"{P}/grants", body(["web_search", "broker__unrelated_tool"]), auto_session=False))
    # direct SQL: the runtime role as main, and the table owner itself (the trigger is not a policy: it binds everybody)
    ins = ("INSERT INTO hq.grants (tenant_id, grantor, grantee, operations, valid_until) VALUES ('alpha', %s, 'mizan', %s, now() + interval '1 hour')"
           " RETURNING grant_id")
    assert call(hq_db.runtime_dsn, "main", ins, ("agent:main", ["broker__media_generate"])) == ("err", "HQ422")
    assert call(hq_db.runtime_dsn, "main", ins, ("agent:main", ["broker__d*"])) == ("err", "HQ422")                 # a wildcard reaching in
    with pytest.raises(psycopg.Error) as e:
        owner_sql.execute(ins, ("owner", ["broker__media_generate"]))
    assert e.value.sqlstate == "HQ422"
    assert call(hq_db.runtime_dsn, "main", ins, ("agent:main", ["broker__other"]))[0] == "ok"
    assert owner_sql.execute("SELECT count(*) FROM hq.grants WHERE operations && ARRAY['broker__media_generate', 'broker__*']").fetchone()[0] == 0


def test_a_grant_on_a_vocabulary_operation_is_dead_while_its_caps_are_not_enforced(hq, owner_sql):
    """(D) check_grant / preflight require hq.operation_enabled for vocabulary operations: a grant issued while the caps were enforced (or
    before the gate existed) stops working the moment the operation is switched off again."""
    seed(hq)
    t, key = task_session(hq)
    op = "broker__media_generate"
    ok(hq.owner(f"{P}/grants", {"tenant_id": "alpha", "grantee": "mizan", "operations": [op, "hq__other_tool"], "ttl_seconds": 3600}))
    pf = lambda o: ok(hq.agent("mizan", f"{P}/preflight", {"agent_id": "mizan", "session_key": key, "operation": o}, auto_session=False))
    chk = lambda o: ok(hq.agent("mizan", f"{P}/grants/check", {"agent_id": "mizan", "session_key": key, "operation": o}, auto_session=False))
    assert pf(op)["decision"] == "allow" and chk(op)["active"] is True
    disable_caps(owner_sql)
    p = pf(op)
    assert p["decision"] == "deny" and p["reasons"] == ["operation_caps_not_enforced"]
    assert chk(op)["active"] is False
    assert pf("hq__other_tool")["decision"] == "allow"                                                             # outside the vocabulary: unaffected
    owner_sql.execute("UPDATE hq.grantable_operations SET caps_enforced = true WHERE pattern = 'broker__media_*'")
    assert pf(op)["decision"] == "allow"


def test_task_chain_and_task_related_answer_only_for_a_readable_tenant(hq, hq_db):
    """Round 4: the two SECURITY DEFINER helpers were callable by any runtime principal for any tenant (an ancestry / relatedness oracle)."""
    seed(hq)                                                                       # mizan: alpha only; rawaj: beta
    root = new_task(hq, tenant="beta", assignee="rawaj", title="beta root")
    child = new_task(hq, tenant="beta", assignee="rawaj", title="beta child", parent=root["task_id"])
    d = hq_db.runtime_dsn
    chain = "SELECT hq.task_chain('beta', %s)"
    rel = "SELECT hq.task_related('beta', %s, %s)"
    for outsider in ("mizan", "mimar"):
        assert call(d, outsider, "SELECT count(*) FROM hq.tasks WHERE tenant_id = 'beta'") == ("ok", 0)               # RLS hides them ...
        assert call(d, outsider, chain, (child["task_id"],)) == ("ok", [])                                          # ... and so do the helpers
        assert call(d, outsider, rel, (child["task_id"], root["task_id"])) == ("ok", False)
        assert call(d, outsider, rel, (child["task_id"], child["task_id"])) == ("ok", False)
    kind, val = call(d, "rawaj", chain, (child["task_id"],))
    assert kind == "ok" and [str(x) for x in val] == [child["task_id"], root["task_id"]]
    assert call(d, "rawaj", rel, (child["task_id"], root["task_id"])) == ("ok", True)
    with as_principal(d, OWNER) as c:
        assert c.execute(rel, (root["task_id"], child["task_id"])).fetchone()[0] is True
