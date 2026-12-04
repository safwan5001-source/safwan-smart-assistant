"""Migration 0007 (B4, P2-B4-2) on a real PostgreSQL (CI: 16 and 18): RLS, composite keys, the single legacy row bound to the
approved owner, pins, column-level grants, the send state machine, idempotency, upgrade from 0006 and locks.

Every check runs as the restricted runtime role (`SET ROLE safwan_app`, RLS applies) unless it says it uses the owner/superuser
connection on purpose (to prove a guarantee holds even when RLS is bypassed)."""
from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest

from app.db import smoke
from app.db.migrate import MIGRATIONS_DIR, migrate
from app.db.scope import owner_transaction
from tests import pg_support

OWNER = UUID("0aaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
OTHER = UUID("0bbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
LEGACY = UUID("6c656761-6379-4000-8000-000000000000")
SHA = b"\x01" * 32


@pytest.fixture
def accounts(pg_owner):
    pg_owner.execute("INSERT INTO accounts (id, display_name, created_at) VALUES (%s, 'owner', now() - interval '2 days'), "
                     "(%s, 'other', now() - interval '1 day')", (OWNER, OTHER))
    return pg_owner


def thread(conn, account: UUID, tid: UUID | None = None, **cols) -> UUID:
    tid = tid or uuid4()
    row = {"account_id": account, "id": tid, "title": "t", **cols}
    with owner_transaction(conn, account):
        conn.execute(f"INSERT INTO basht_threads ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})", list(row.values()))
    return tid


def send_row(conn, account: UUID, tid: UUID, k: UUID | None = None, **cols) -> UUID:
    k = k or uuid4()
    names = ["account_id", "client_msg_id", "thread_id", "body_sha256", *cols]
    with owner_transaction(conn, account):
        conn.execute(f"INSERT INTO basht_sends ({', '.join(names)}) VALUES ({', '.join(['%s'] * len(names))})",
                     [account, k, tid, SHA, *cols.values()])
    return k


# ── structure: RLS, FORCE, grants (the smoke check's single source of truth) ──────────────────────────────────────────────
def test_rls_force_and_exact_runtime_privileges(pg_app, accounts):
    for t in ("basht_threads", "basht_sends"):
        assert accounts.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s", (t,)).fetchone() == (True, True)
        for p in ("DELETE", "TRUNCATE", "UPDATE", "REFERENCES", "TRIGGER"):
            assert pg_app.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, p)).fetchone()[0] is False, (t, p)
        for p in ("SELECT", "INSERT"):
            assert pg_app.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, p)).fetchone()[0] is True, (t, p)
    assert smoke._privilege_matrix(pg_app) and smoke._rls_flags(pg_app) and smoke._policies_filter_by_account_scope(pg_app)


def test_runtime_cannot_change_identity_columns(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    k = send_row(pg_app, OWNER, tid)
    for sql in ("UPDATE basht_threads SET id = gen_random_uuid()", "UPDATE basht_threads SET legacy = true",
                "UPDATE basht_threads SET account_id = %s", "UPDATE basht_threads SET created_at = now()",
                "UPDATE basht_sends SET body_sha256 = %s", "UPDATE basht_sends SET thread_id = gen_random_uuid()",
                "UPDATE basht_sends SET client_msg_id = gen_random_uuid()", "UPDATE basht_sends SET created_at = now()",
                "UPDATE basht_sends SET supersedes = client_msg_id", "DELETE FROM basht_threads", "DELETE FROM basht_sends"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), owner_transaction(pg_app, OWNER):
            args = (OTHER,) if "account_id = %s" in sql else (b"\x02" * 32,) if "body_sha256" in sql else ()
            pg_app.execute(sql, args)
    assert accounts.execute("SELECT count(*) FROM basht_sends WHERE client_msg_id = %s", (k,)).fetchone()[0] == 1


# ── account isolation ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_another_account_reads_updates_and_inserts_nothing(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    send_row(pg_app, OWNER, tid)
    with owner_transaction(pg_app, OTHER):
        assert pg_app.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 0
        assert pg_app.execute("SELECT count(*) FROM basht_sends").fetchone()[0] == 0
        assert pg_app.execute("UPDATE basht_threads SET title = 'x' WHERE id = %s", (tid,)).rowcount == 0
        assert pg_app.execute("UPDATE basht_sends SET state = 'unknown'").rowcount == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege), owner_transaction(pg_app, OTHER):
        pg_app.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, gen_random_uuid(), 'x')", (OWNER,))
    assert pg_app.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 0  # no scope: nothing


def test_a_send_can_never_reference_another_accounts_thread_even_bypassing_rls(accounts):
    tid = thread(accounts, OWNER)  # superuser: RLS does not apply to this connection at all
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        accounts.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256) VALUES (%s, gen_random_uuid(), %s, %s)",
                         (OTHER, tid, SHA))


def test_a_thread_id_is_unique_across_accounts(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    with pytest.raises(psycopg.errors.UniqueViolation):
        thread(pg_app, OTHER, tid)
    with pytest.raises(psycopg.errors.UniqueViolation):
        accounts.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 'x')", (OTHER, tid))


def test_a_client_msg_id_is_unique_per_account_and_across_accounts(pg_app, accounts):
    a, b = thread(pg_app, OWNER), thread(pg_app, OTHER)
    k = send_row(pg_app, OWNER, a)
    with pytest.raises(psycopg.errors.UniqueViolation):
        send_row(pg_app, OWNER, a, k)
    with pytest.raises(psycopg.errors.UniqueViolation):
        send_row(pg_app, OTHER, b, k)
    with owner_transaction(pg_app, OTHER):  # the API's insert: no error, no row, and nothing of the owner's is visible
        assert pg_app.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256) VALUES (%s, %s, %s, %s) "
                              "ON CONFLICT DO NOTHING RETURNING 1", (OTHER, k, b, SHA)).fetchone() is None


def test_an_account_delete_cascades_through_both_tables(accounts, pg_app):
    tid = thread(pg_app, OWNER)
    send_row(pg_app, OWNER, tid)
    accounts.execute("DELETE FROM accounts WHERE id = %s", (OWNER,))
    assert accounts.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 0
    assert accounts.execute("SELECT count(*) FROM basht_sends").fetchone()[0] == 0


# ── the legacy conversation: one row, the approved owner's only ─────────────────────────────────────────────────────────────
def claim(conn, account: UUID):
    with owner_transaction(conn, account):
        return conn.execute("INSERT INTO basht_threads (account_id, id, legacy, title) VALUES (%s, %s, true, 'legacy') "
                            "ON CONFLICT DO NOTHING RETURNING 1", (account, LEGACY)).fetchone()


def test_only_the_approved_owner_can_claim_the_legacy_row(pg_app, accounts):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # the restrictive INSERT policy, even while nobody holds it
        claim(pg_app, OTHER)
    assert claim(pg_app, OWNER) == (1,)
    assert claim(pg_app, OWNER) is None  # a second claim is a no-op, not an error
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # claimed or not, a non-owner is refused by the policy itself
        claim(pg_app, OTHER)
    with owner_transaction(pg_app, OTHER):
        assert pg_app.execute("SELECT count(*) FROM basht_threads WHERE legacy").fetchone()[0] == 0


def test_there_is_one_legacy_row_with_the_fixed_id_for_any_role(accounts):
    accounts.execute("INSERT INTO basht_threads (account_id, id, legacy, title) VALUES (%s, %s, true, 'l')", (OWNER, LEGACY))
    with pytest.raises(psycopg.errors.UniqueViolation):  # global single-legacy index (and UNIQUE id), superuser included
        accounts.execute("INSERT INTO basht_threads (account_id, id, legacy, title) VALUES (%s, %s, true, 'l')", (OTHER, LEGACY))
    with pytest.raises(psycopg.errors.CheckViolation):  # a legacy row with another id
        accounts.execute("INSERT INTO basht_threads (account_id, id, legacy, title) VALUES (%s, gen_random_uuid(), true, 'l')", (OTHER,))
    with pytest.raises(psycopg.errors.CheckViolation):  # an ordinary thread can never take the legacy id
        accounts.execute("DELETE FROM basht_threads")
        accounts.execute("INSERT INTO basht_threads (account_id, id, legacy, title) VALUES (%s, %s, false, 'l')", (OWNER, LEGACY))


def test_the_owner_rule_is_auth_ensure_owner(accounts, pg_app):
    q = lambda a: pg_app.execute("SELECT basht_is_owner(%s)", (a,)).fetchone()[0]  # noqa: E731
    assert accounts.execute("SELECT auth_ensure_owner()").fetchone()[0] == OWNER
    assert (q(OWNER), q(OTHER), q(None), q(uuid4())) == (True, False, False, False)
    accounts.execute("UPDATE accounts SET disabled_at = now() WHERE id = %s", (OWNER,))
    assert accounts.execute("SELECT auth_ensure_owner()").fetchone()[0] == OTHER and q(OTHER) is True and q(OWNER) is False
    accounts.execute("UPDATE accounts SET disabled_at = now()")
    assert accounts.execute("SELECT auth_ensure_owner()").fetchone()[0] is None and q(OTHER) is False  # nobody: fail closed


def test_two_accounts_racing_for_the_legacy_row_cannot_both_win(pg_dsn, accounts):
    """Concurrent claims (owner + other, and owner + owner): exactly one row, always the owner's, never an error for the owner."""
    for rivals in ((OWNER, OTHER), (OWNER, OWNER), (OTHER, OWNER)):
        accounts.execute("DELETE FROM basht_threads")
        barrier, results = threading.Barrier(2), {}

        def go(i, acct):
            c = pg_support.runtime_connection(pg_dsn)
            try:
                barrier.wait(5)
                results[i] = claim(c, acct)
            except psycopg.errors.InsufficientPrivilege:
                results[i] = "refused"
            finally:
                c.close()
        ts = [threading.Thread(target=go, args=(i, a)) for i, a in enumerate(rivals)]
        [t.start() for t in ts]
        [t.join(10) for t in ts]
        assert accounts.execute("SELECT account_id FROM basht_threads WHERE legacy").fetchall() == [(OWNER,)], rivals
        for i, a in enumerate(rivals):
            assert results[i] == "refused" if a == OTHER else results[i] in ((1,), None)


def test_the_legacy_row_can_be_archived_never_hidden(pg_app, accounts):
    claim(pg_app, OWNER)
    with owner_transaction(pg_app, OWNER):
        assert pg_app.execute("UPDATE basht_threads SET archived_at = now() WHERE legacy").rowcount == 1
    with pytest.raises(psycopg.errors.CheckViolation), owner_transaction(pg_app, OWNER):
        pg_app.execute("UPDATE basht_threads SET hidden_at = now() WHERE legacy")


# ── pins ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def pin(conn, account: UUID, tid: UUID) -> None:
    with owner_transaction(conn, account):
        conn.execute("UPDATE basht_threads SET pinned_at = COALESCE(pinned_at, now()) WHERE id = %s", (tid,))


def test_at_most_five_pins_the_legacy_one_included(pg_app, accounts):
    claim(pg_app, OWNER)
    pin(pg_app, OWNER, LEGACY)
    tids = [thread(pg_app, OWNER) for _ in range(6)]
    for t in tids[:4]:
        pin(pg_app, OWNER, t)
    with pytest.raises(psycopg.errors.CheckViolation) as e:
        pin(pg_app, OWNER, tids[4])
    assert e.value.diag.constraint_name == "basht_threads_pin_limit"
    pin(pg_app, OWNER, tids[0])  # re-pinning a pinned one is not a new pin
    with owner_transaction(pg_app, OWNER):
        pg_app.execute("UPDATE basht_threads SET pinned_at = NULL WHERE id = %s", (LEGACY,))
    pin(pg_app, OWNER, tids[4])
    other = [thread(pg_app, OTHER) for _ in range(5)]  # the limit is per account
    for t in other:
        pin(pg_app, OTHER, t)
    with pytest.raises(psycopg.errors.CheckViolation), owner_transaction(pg_app, OWNER):  # a pinned INSERT counts too
        pg_app.execute("INSERT INTO basht_threads (account_id, id, title, pinned_at) VALUES (%s, gen_random_uuid(), 'p', now())", (OWNER,))


def test_concurrent_pins_never_exceed_the_limit(pg_dsn, accounts, pg_app):
    """Two transactions pin the 5th and 6th at the same time: the trigger's per-account lock makes the second wait and count 5."""
    tids = [thread(pg_app, OWNER) for _ in range(6)]
    for t in tids[:4]:
        pin(pg_app, OWNER, t)
    c1, c2 = pg_support.runtime_connection(pg_dsn), pg_support.runtime_connection(pg_dsn)
    out = {}
    try:
        c1.execute("BEGIN")
        c1.execute("SELECT set_config('app.account_id', %s, true)", (str(OWNER),))
        c1.execute("UPDATE basht_threads SET pinned_at = now() WHERE id = %s", (tids[4],))  # uncommitted 5th pin

        def second():
            try:
                pin(c2, OWNER, tids[5])
                out["2"] = "pinned"
            except psycopg.errors.CheckViolation:
                out["2"] = "limit"
        t = threading.Thread(target=second)
        t.start()
        time.sleep(0.5)
        c1.execute("COMMIT")
        t.join(10)
    finally:
        c1.close()
        c2.close()
    assert out["2"] == "limit"
    assert accounts.execute("SELECT count(*) FROM basht_threads WHERE pinned_at IS NOT NULL").fetchone()[0] == 5


def test_a_pinned_thread_is_active(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    pin(pg_app, OWNER, tid)
    for col in ("archived_at", "hidden_at"):
        with pytest.raises(psycopg.errors.CheckViolation), owner_transaction(pg_app, OWNER):
            pg_app.execute(f"UPDATE basht_threads SET {col} = now() WHERE id = %s", (tid,))
    with owner_transaction(pg_app, OWNER):
        assert pg_app.execute("UPDATE basht_threads SET archived_at = now(), pinned_at = NULL WHERE id = %s", (tid,)).rowcount == 1


def test_thread_value_checks(pg_app, accounts):
    for cols in ({"title": ""}, {"title": "x" * 81}, {"title": "a\nb"}, {"title_source": "excerpt"}, {"version": 0}):
        with pytest.raises(psycopg.errors.CheckViolation), owner_transaction(pg_app, OWNER):
            row = {"title": "t", **cols}
            pg_app.execute(f"INSERT INTO basht_threads (account_id, id, {', '.join(row)}) VALUES (%s, gen_random_uuid(), {', '.join(['%s'] * len(row))})",
                           [OWNER, *row.values()])


# ── sends: the run/state checks and the transition trigger ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("cols", [
    {"state": "accepted"},                                              # accepted without a run
    {"state": "accepted", "run_id": "x", "engine_boot": "a1b2c3d4e5f6"},  # run_id must be the client_msg_id
    {"state": "reserved", "engine_boot": "A1B2C3D4E5F6"},               # boot: 12 lowercase hex
    {"state": "rejected"},                                              # rejected needs its refusal code
    {"state": "unknown", "refusal": "busy"},                            # a refusal only on a rejected send
    {"state": "rejected", "refusal": "Busy"},                           # refusal: a lowercase token
    {"state": "sent"},
])
def test_send_value_checks(pg_app, accounts, cols):
    tid = thread(pg_app, OWNER)
    with pytest.raises(psycopg.errors.CheckViolation):
        send_row(pg_app, OWNER, tid, **cols)


ALLOWED = {("reserved", "accepted"), ("reserved", "rejected"), ("reserved", "unknown"), ("accepted", "done"), ("accepted", "failed"),
           ("accepted", "stopped"), ("accepted", "interrupted"), ("interrupted", "done"), ("interrupted", "failed"),
           ("interrupted", "stopped"), ("interrupted", "abandoned"), ("unknown", "accepted"), ("unknown", "reserved"),
           ("unknown", "abandoned"), ("rejected", "superseded"), ("rejected", "abandoned")}
STATES = ("reserved", "accepted", "done", "failed", "stopped", "interrupted", "unknown", "rejected", "abandoned", "superseded")
RUN = ("accepted", "done", "failed", "stopped", "interrupted")


def _cols(state: str, k: UUID) -> dict:
    return {"state": state, **({"run_id": str(k), "engine_boot": "a1b2c3d4e5f6"} if state in RUN else {}),
            **({"refusal": "busy"} if state in ("rejected", "superseded") else {})}


def test_every_state_transition_is_exactly_the_state_machine(accounts):
    """All 90 moves, as the table OWNER (the trigger binds every role, not only the runtime)."""
    tid = thread(accounts, OWNER)
    for a in STATES:
        for b in STATES:
            if a == b:
                continue
            k = uuid4()
            accounts.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256, state, run_id, engine_boot, refusal) "
                             "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", (OWNER, k, tid, SHA, a, *[_cols(a, k).get(c) for c in ("run_id", "engine_boot", "refusal")]))
            new = _cols(b, k)
            try:
                accounts.execute("UPDATE basht_sends SET state = %s, run_id = %s, engine_boot = %s, refusal = %s WHERE client_msg_id = %s",
                                 (b, new.get("run_id"), new.get("engine_boot"), new.get("refusal"), k))
                moved = True
            except psycopg.errors.CheckViolation as e:
                moved = False
                assert e.diag.constraint_name in ("basht_sends_transition", "basht_sends_run_state", "basht_sends_refusal_state"), (a, b)
            assert moved == ((a, b) in ALLOWED), (a, b)


def test_a_resend_is_refused_after_24h_after_a_final_refusal_or_once_closed(accounts):
    tid = thread(accounts, OWNER)
    old = send_row(accounts, OWNER, tid, state="unknown", created_at="2020-01-01T00:00:00Z")
    closed = send_row(accounts, OWNER, tid, state="unknown", resend_closed="session_changed")
    final = send_row(accounts, OWNER, tid, state="rejected", refusal="too_large")
    old_rejected = send_row(accounts, OWNER, tid, state="rejected", refusal="busy", created_at="2020-01-01T00:00:00Z")
    ok = send_row(accounts, OWNER, tid, state="rejected", refusal="busy")
    for k, sql in ((old, "state = 'reserved', attempt = attempt + 1"), (closed, "state = 'reserved', attempt = attempt + 1"),
                   (final, "state = 'superseded'"), (old_rejected, "state = 'superseded'")):
        with pytest.raises(psycopg.errors.CheckViolation):
            accounts.execute(f"UPDATE basht_sends SET {sql} WHERE client_msg_id = %s", (k,))
    accounts.execute("UPDATE basht_sends SET state = 'superseded' WHERE client_msg_id = %s", (ok,))


def test_the_trigger_covers_every_column(accounts):
    """Review M-4: a refusal never changes on its own (that was a two-step bypass of the final-refusal rule); the attempt moves only
    with a same-id resend, by one; a closed resend stays closed."""
    tid = thread(accounts, OWNER)
    final = send_row(accounts, OWNER, tid, state="rejected", refusal="too_large")
    unknown = send_row(accounts, OWNER, tid, state="unknown", resend_closed="window")
    for k, sql in ((final, "refusal = 'busy'"), (unknown, "attempt = 5"), (unknown, "resend_closed = NULL"),
                   (unknown, "state = 'reserved', attempt = attempt + 2")):
        with pytest.raises(psycopg.errors.CheckViolation):
            accounts.execute(f"UPDATE basht_sends SET {sql} WHERE client_msg_id = %s", (k,))


def test_a_successor_needs_its_superseded_send(accounts, pg_app):
    tid, other = thread(pg_app, OWNER), thread(pg_app, OWNER)
    k = send_row(pg_app, OWNER, tid, state="rejected", refusal="busy")
    with pytest.raises(psycopg.errors.CheckViolation):  # not superseded yet
        send_row(pg_app, OWNER, tid, supersedes=k)
    accounts.execute("UPDATE basht_sends SET state = 'superseded' WHERE client_msg_id = %s", (k,))
    with pytest.raises(psycopg.errors.CheckViolation):  # another conversation
        send_row(pg_app, OWNER, other, supersedes=k)
    with pytest.raises(psycopg.errors.CheckViolation):  # round-2 M-a: a successor with a NEW created_at would extend the 24 h window
        send_row(pg_app, OWNER, tid, supersedes=k)
    root_at = accounts.execute("SELECT created_at FROM basht_sends WHERE client_msg_id = %s", (k,)).fetchone()[0]
    send_row(pg_app, OWNER, tid, supersedes=k, created_at=root_at)
    with pytest.raises(psycopg.errors.UniqueViolation):  # one successor only
        send_row(pg_app, OWNER, tid, supersedes=k, created_at=root_at)


# ── the migration itself: idempotent, additive, upgrade from 0006, locks ─────────────────────────────────────────────────────
def _catalog(conn) -> list:
    return conn.execute(
        "SELECT c.relname, c.relkind, c.relrowsecurity, c.relforcerowsecurity, pg_get_userbyid(c.relowner), c.relacl::text, "
        " (SELECT string_agg(pg_get_constraintdef(o.oid) || o.conname, ';' ORDER BY o.conname) FROM pg_constraint o WHERE o.conrelid = c.oid), "
        " (SELECT string_agg(policyname || permissive || cmd || coalesce(qual, '') || coalesce(with_check, ''), ';' ORDER BY policyname) FROM pg_policies p WHERE p.tablename = c.relname), "
        " (SELECT string_agg(tgname || pg_get_triggerdef(t.oid), ';' ORDER BY tgname) FROM pg_trigger t WHERE t.tgrelid = c.oid AND NOT t.tgisinternal), "
        " (SELECT string_agg(a.attname || coalesce(a.attacl::text, ''), ';' ORDER BY a.attnum) FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0) "
        "FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace ORDER BY 1").fetchall() + conn.execute(
        "SELECT proname, prosrc, proconfig::text, proacl::text FROM pg_proc WHERE pronamespace = 'public'::regnamespace ORDER BY 1").fetchall()


def test_migration_is_idempotent_through_the_runner_and_by_hand():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            assert "0008" in migrate(c)
            assert migrate(c) == []
            before = _catalog(c)
            sql = (MIGRATIONS_DIR / "0007_basht_threads.sql").read_bytes()
            for _ in range(2):  # the file itself, run again by hand (in a transaction, as the runner does): a no-op
                with c.transaction():
                    c.execute(sql)
            assert _catalog(c) == before
    finally:
        next(gen, None)


def test_a_wrongly_shaped_existing_table_is_refused_and_nothing_is_left_behind():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0006")
            c.execute("CREATE TABLE basht_threads (id uuid PRIMARY KEY)")
            with pytest.raises(psycopg.Error):  # whichever statement notices first (an index on a missing column, the shape check)
                migrate(c)
            assert c.execute("SELECT to_regclass('basht_sends'), to_regprocedure('basht_is_owner(uuid)')").fetchone() == (None, None)
            assert c.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == "0006"
    finally:
        next(gen, None)


def _migrate_until(conn, last: str, tmp: Path | None = None) -> None:
    import tempfile
    d = Path(tempfile.mkdtemp())
    try:
        for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if f.name[:4] <= last:
                shutil.copy(f, d / f.name)
        migrate(conn, d)
    finally:
        shutil.rmtree(d)


def test_upgrade_from_0006_with_data_changes_no_existing_row_and_takes_no_lock_but_a_brief_one_on_accounts():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0006")
            from app.auth.sessions import create_session
            c.execute("INSERT INTO accounts (id, display_name) VALUES (%s, 'owner'), (%s, 'other')", (OWNER, OTHER))
            c.execute("INSERT INTO sync_records (account_id, kind, id, body) VALUES (%s, 'task', gen_random_uuid(), '{\"n\":1}')", (OWNER,))
            c.execute("INSERT INTO audit_log (account_id, event) VALUES (%s, 'x')", (OWNER,))
            create_session(c, OWNER)
            tables = [r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' "
                                              "AND relname <> 'schema_migrations' ORDER BY 1")]
            snap = {t: c.execute(f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x").fetchone()[0] for t in tables}
            # locks the migration holds on PRE-EXISTING tables, observed from inside its transaction before it commits
            sql = (MIGRATIONS_DIR / "0007_basht_threads.sql").read_bytes()
            with c.transaction(force_rollback=True):
                c.execute(sql)
                held = set(c.execute("SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                                     "WHERE l.pid = pg_backend_pid() AND c.relname = ANY(%s)", (tables,)).fetchall())
            assert held <= {("accounts", "ShareRowExclusiveLock"), ("accounts", "AccessShareLock")}, held
            assert migrate(c)[:2] == ["0007", "0008"]
            assert {t: c.execute(f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x").fetchone()[0] for t in tables} == snap
            assert c.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 0  # no backfill: the legacy row is claimed at first use
    finally:
        next(gen, None)


def test_a_busy_accounts_table_makes_the_migration_fail_fast_instead_of_queueing():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c, psycopg.connect(dsn, autocommit=True) as blocker:
            _migrate_until(c, "0006")
            blocker.execute("BEGIN")
            blocker.execute("LOCK TABLE accounts IN ROW EXCLUSIVE MODE")  # a long-running account write
            c.execute("SET statement_timeout = '20s'")  # a deadline for this test only: without lock_timeout it would wait (and fail here)
            started = time.monotonic()
            with pytest.raises(psycopg.errors.LockNotAvailable):
                migrate(c)
            assert time.monotonic() - started < 15
            blocker.execute("ROLLBACK")
            assert c.execute("SELECT to_regclass('basht_threads')").fetchone()[0] is None
            assert migrate(c)[:2] == ["0007", "0008"]
    finally:
        next(gen, None)


def test_an_interrupted_send_can_be_abandoned_keeping_its_run(accounts):
    """Codex P2 (WIP 2b012ed): interrupted -> abandoned keeps run_id / engine_boot; the run CHECK must allow it."""
    tid = thread(accounts, OWNER)
    k = uuid4()
    send_row(accounts, OWNER, tid, k, state="interrupted", run_id=str(k), engine_boot="a1b2c3d4e5f6")
    accounts.execute("UPDATE basht_sends SET state = 'abandoned' WHERE client_msg_id = %s", (k,))
    assert accounts.execute("SELECT state, run_id FROM basht_sends WHERE client_msg_id = %s", (k,)).fetchone() == ("abandoned", str(k))
    with pytest.raises(psycopg.errors.CheckViolation):  # a run id without its boot (or the reverse) is never valid
        send_row(accounts, OWNER, tid, state="abandoned", engine_boot="a1b2c3d4e5f6")


def test_a_table_with_an_extra_column_is_refused_by_the_shape_check():
    """Every statement of 0007 would succeed on this table (IF NOT EXISTS skips it, its columns exist): only the final shape check
    can notice that it is not the table 0007 defines."""
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0006")
            with c.transaction():
                c.execute((MIGRATIONS_DIR / "0007_basht_threads.sql").read_bytes())  # applied by hand, NOT recorded
                c.execute("ALTER TABLE basht_sends ADD COLUMN note text")
            with pytest.raises(psycopg.errors.RaiseException, match="unexpected shape"):
                migrate(c)
            assert c.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == "0006"
    finally:
        next(gen, None)


def test_the_visible_limit_is_enforced_by_the_database_for_create_and_unhide(pg_app, accounts):
    """Codex P2 (c404dcb): 500 visible conversations per account (the legacy one not counted), for an INSERT and for an unhide."""
    hidden = thread(pg_app, OWNER, hidden_at="2026-01-01T00:00:00Z")
    accounts.execute("INSERT INTO basht_threads (account_id, id, title) SELECT %s, gen_random_uuid(), 't' FROM generate_series(1, 500)", (OWNER,))
    claim(pg_app, OWNER)  # the legacy row is not counted
    for sql, args in (("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, gen_random_uuid(), 'x')", (OWNER,)),
                      ("UPDATE basht_threads SET hidden_at = NULL WHERE id = %s", (hidden,))):
        with pytest.raises(psycopg.errors.CheckViolation) as e, owner_transaction(pg_app, OWNER):
            pg_app.execute(sql, args)
        assert e.value.diag.constraint_name == "basht_threads_visible_limit"
    thread(pg_app, OTHER)  # per account
    with owner_transaction(pg_app, OWNER):  # hiding one frees a slot; a hidden insert is always allowed
        pg_app.execute("UPDATE basht_threads SET hidden_at = now() WHERE id = (SELECT id FROM basht_threads WHERE NOT legacy AND hidden_at IS NULL LIMIT 1)")
        pg_app.execute("UPDATE basht_threads SET hidden_at = NULL WHERE id = %s", (hidden,))
        pg_app.execute("INSERT INTO basht_threads (account_id, id, title, hidden_at) VALUES (%s, gen_random_uuid(), 'h', now())", (OWNER,))


def test_concurrent_unhide_and_insert_at_the_last_slot_never_exceed_the_limit(pg_dsn, accounts, pg_app):
    """The trigger's own lock (no API involved): an uncommitted insert into the last slot makes a concurrent unhide wait and fail."""
    hidden = thread(pg_app, OWNER, hidden_at="2026-01-01T00:00:00Z")
    accounts.execute("INSERT INTO basht_threads (account_id, id, title) SELECT %s, gen_random_uuid(), 't' FROM generate_series(1, 499)", (OWNER,))
    c1, c2 = pg_support.runtime_connection(pg_dsn), pg_support.runtime_connection(pg_dsn)
    out = {}
    try:
        c1.execute("BEGIN")
        c1.execute("SELECT set_config('app.account_id', %s, true)", (str(OWNER),))
        c1.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, gen_random_uuid(), 'last')", (OWNER,))  # uncommitted 500th

        def second():
            try:
                with owner_transaction(c2, OWNER):
                    c2.execute("UPDATE basht_threads SET hidden_at = NULL WHERE id = %s", (hidden,))
                out["2"] = "unhidden"
            except psycopg.errors.CheckViolation:
                out["2"] = "limit"
        t = threading.Thread(target=second)
        t.start()
        time.sleep(0.5)
        c1.execute("COMMIT")
        t.join(10)
    finally:
        c1.close()
        c2.close()
    assert out["2"] == "limit"
    assert accounts.execute("SELECT count(*) FROM basht_threads WHERE NOT legacy AND hidden_at IS NULL").fetchone()[0] == 500


def test_a_non_unique_index_of_the_same_name_is_refused_by_the_shape_check():
    """Round-2 M-i: IF NOT EXISTS skips an existing index of the same name; only the shape check can notice it is not unique."""
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0006")
            with c.transaction():
                c.execute((MIGRATIONS_DIR / "0007_basht_threads.sql").read_bytes())  # applied by hand, NOT recorded
                c.execute("DROP INDEX basht_sends_successor")
                c.execute("CREATE INDEX basht_sends_successor ON basht_sends (account_id, supersedes)")
            with pytest.raises(psycopg.errors.RaiseException, match="indexes"):
                migrate(c)
    finally:
        next(gen, None)


def test_the_owner_account_function_is_the_owner_rule(accounts, pg_app):
    assert pg_app.execute("SELECT basht_owner_account()").fetchone()[0] == OWNER == accounts.execute("SELECT auth_ensure_owner()").fetchone()[0]
    accounts.execute("UPDATE accounts SET disabled_at = now()")
    assert pg_app.execute("SELECT basht_owner_account()").fetchone()[0] is None
    assert accounts.execute("SELECT count(*) FROM accounts").fetchone()[0] == 2  # it never creates one
