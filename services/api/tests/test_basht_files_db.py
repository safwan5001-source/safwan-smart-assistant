"""Migration 0009 (B7) on a real PostgreSQL (CI: 16 and 18): basht_files, the owner's documents.

Every check runs as the restricted runtime role (`SET ROLE safwan_app`, RLS applies) unless it says it uses the owner/superuser
connection on purpose (to prove a guarantee holds even when RLS is bypassed)."""
from __future__ import annotations

import time
from uuid import UUID, uuid4

import psycopg
import pytest

from app.db import smoke
from app.db.migrate import MIGRATIONS_DIR, migrate
from app.db.scope import owner_transaction
from tests import pg_support
from tests.test_basht_threads_db import _catalog, _migrate_until

OWNER = UUID("0aaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
OTHER = UUID("0bbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
SQL = MIGRATIONS_DIR / "0009_basht_files.sql"


@pytest.fixture
def accounts(pg_owner):
    pg_owner.execute("INSERT INTO accounts (id, display_name, created_at) VALUES (%s, 'owner', now() - interval '2 days'), "
                     "(%s, 'other', now() - interval '1 day')", (OWNER, OTHER))
    return pg_owner


def thread(conn, account: UUID) -> UUID:
    tid = uuid4()
    with owner_transaction(conn, account):
        conn.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 't')", (account, tid))
    return tid


def a_send(conn, account: UUID, tid: UUID) -> UUID:
    k = uuid4()
    with owner_transaction(conn, account):
        conn.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256) VALUES (%s, %s, %s, %s)",
                     (account, k, tid, b"\x01" * 32))
    return k


def a_file(conn, account: UUID, *, name: str = "عقد.pdf", engine_id: str | None = None, **cols) -> UUID:
    fid = uuid4()
    base = {"id": fid, "account_id": account, "engine_id": engine_id or uuid4().hex, "direction": "in", "name": name, "kind": "pdf",
            "mime": "application/pdf", "size": 10, "sha256": "a" * 64, **cols}
    with owner_transaction(conn, account):
        conn.execute(f"INSERT INTO basht_files ({', '.join(base)}) VALUES ({', '.join(['%s'] * len(base))})", tuple(base.values()))
    return fid


# ── structure ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_rls_force_and_exact_runtime_privileges(pg_app, accounts):
    t = "basht_files"
    assert accounts.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s", (t,)).fetchone() == (True, True)
    for p in ("DELETE", "TRUNCATE", "UPDATE", "REFERENCES", "TRIGGER"):  # UPDATE is column-level only
        assert pg_app.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, p)).fetchone()[0] is False, p
    for p in ("SELECT", "INSERT"):
        assert pg_app.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, p)).fetchone()[0] is True, p
    cols = {c for (c,) in pg_app.execute("SELECT column_name FROM information_schema.columns WHERE table_name = %s", (t,)).fetchall()
            if pg_app.execute("SELECT has_column_privilege(current_user, %s, %s, 'UPDATE')", (t, c)).fetchone()[0]}
    assert cols == {"state", "thread_id", "client_msg_id", "n", "extract", "deleted_at", "expires_at"} == smoke.EXPECTED_UPDATABLE_COLUMNS[t]
    assert smoke.EXPECTED_TABLE_PRIVILEGES[t] == {"SELECT", "INSERT"} and smoke.EXPECTED_RLS_FLAGS[t] == (True, True)


def test_rls_isolates_accounts_as_the_runtime_role(pg_app, accounts):
    a = a_file(pg_app, OWNER, name="سري للمالك.pdf")
    b = a_file(pg_app, OTHER, name="للآخر.pdf")
    with owner_transaction(pg_app, OTHER):
        assert [r[0] for r in pg_app.execute("SELECT id FROM basht_files").fetchall()] == [b]
        assert pg_app.execute("UPDATE basht_files SET state = 'deleted', deleted_at = now() WHERE id = %s", (a,)).rowcount == 0
    with owner_transaction(pg_app, OWNER):
        assert [r[0] for r in pg_app.execute("SELECT id FROM basht_files").fetchall()] == [a]
    # unscoped: nothing at all
    assert pg_app.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0
    # a row for another account cannot be written from this account's scope
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        a_file_in_scope = uuid4()
        with owner_transaction(pg_app, OWNER):
            pg_app.execute("INSERT INTO basht_files (id, account_id, engine_id, direction, name, kind, mime, size, sha256) "
                           "VALUES (%s, %s, %s, 'in', 'x', 'pdf', 'application/pdf', 1, %s)", (a_file_in_scope, OTHER, "b" * 32, "a" * 64))
    assert accounts.execute("SELECT state FROM basht_files WHERE id = %s", (a,)).fetchone()[0] == "staged"


def test_immutable_columns_and_no_delete_for_the_runtime(pg_app, accounts):
    a = a_file(pg_app, OWNER)
    for stmt in ("UPDATE basht_files SET name = 'x'", "UPDATE basht_files SET sha256 = %s" % ("'" + "b" * 64 + "'"),
                 "UPDATE basht_files SET engine_id = %s" % ("'" + "c" * 32 + "'"), "UPDATE basht_files SET account_id = account_id",
                 "DELETE FROM basht_files"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with owner_transaction(pg_app, OWNER):
                pg_app.execute(stmt + " WHERE id = %s", (a,))


def test_a_file_cannot_point_at_another_accounts_conversation_or_send(pg_app, accounts):
    """FK checks bypass RLS: only the composite keys stop a row of OWNER from naming OTHER's thread or send (even as superuser)."""
    t_other = thread(pg_app, OTHER)
    k_other = a_send(pg_app, OTHER, t_other)
    t_own = thread(pg_app, OWNER)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        a_file(accounts, OWNER, thread_id=t_other, client_msg_id=uuid4(), n=1, state="sent")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        accounts.execute("INSERT INTO basht_files (id, account_id, engine_id, direction, name, kind, mime, size, sha256, thread_id, client_msg_id, n, state) "
                         "VALUES (%s, %s, %s, 'in', 'x', 'pdf', 'application/pdf', 1, %s, %s, %s, 1, 'sent')",
                         (uuid4(), OWNER, "d" * 32, "a" * 64, t_own, k_other))


@pytest.mark.parametrize("cols,constraint", [
    ({"engine_id": "../etc"}, "basht_files_engine_id_check"),
    ({"name": "a/b.pdf"}, "basht_files_name_check"),
    ({"name": "a\nb"}, "basht_files_name_check"),
    ({"name": "ب" * 128}, "basht_files_name_check"),      # 256 bytes
    ({"name": ""}, "basht_files_name_check"),
    ({"mime": "text/html; charset=x"}, "basht_files_mime_check"),
    ({"state": "lost"}, "basht_files_state_check"),
    ({"direction": "sideways"}, "basht_files_direction_check"),
    ({"sha256": "XYZ"}, "basht_files_sha256_check"),
    ({"state": "deleted"}, "basht_files_deleted_state"),   # deleted needs deleted_at
    ({"state": "sent"}, "basht_files_binding"),            # sent needs a send
    ({"extract": '"text"'}, "basht_files_extract_check"),
    ({"extract": '{"a": "' + "x" * 9000 + '"}'}, "basht_files_extract_check"),
])
def test_column_checks(pg_app, accounts, cols, constraint):
    with pytest.raises(psycopg.errors.CheckViolation) as e:
        a_file(pg_app, OWNER, **cols)
    assert e.value.diag.constraint_name == constraint


def test_the_engine_id_is_unique_per_account_and_a_position_per_send(pg_app, accounts):
    a_file(pg_app, OWNER, engine_id="e" * 32)
    with pytest.raises(psycopg.errors.UniqueViolation):
        a_file(pg_app, OWNER, engine_id="e" * 32)
    a_file(pg_app, OTHER, engine_id="e" * 32)  # another account's engine is another engine id space as far as the table cares
    t = thread(pg_app, OWNER)
    k = a_send(pg_app, OWNER, t)
    a_file(pg_app, OWNER, thread_id=t, client_msg_id=k, n=1, state="sent")
    with pytest.raises(psycopg.errors.UniqueViolation):
        a_file(pg_app, OWNER, thread_id=t, client_msg_id=k, n=1, state="sent")
    with pytest.raises(psycopg.errors.CheckViolation) as e:
        a_file(pg_app, OWNER, thread_id=t, client_msg_id=k, n=4, state="sent")
    assert e.value.diag.constraint_name == "basht_files_n_check"


def test_the_state_machine_holds_for_every_role(pg_app, accounts):
    t = thread(pg_app, OWNER)
    k = a_send(pg_app, OWNER, t)
    f = a_file(pg_app, OWNER)

    def upd(sql, *args, conn=pg_app):
        if conn is pg_app:
            with owner_transaction(pg_app, OWNER):
                pg_app.execute(sql + " WHERE id = %s", (*args, f))
        else:
            conn.execute(sql + " WHERE id = %s", (*args, f))

    with pytest.raises(psycopg.errors.CheckViolation):  # a binding only as it is sent
        upd("UPDATE basht_files SET thread_id = %s, client_msg_id = %s, n = 1", t, k)
    upd("UPDATE basht_files SET state = 'sent', thread_id = %s, client_msg_id = %s, n = 1", t, k)
    upd("UPDATE basht_files SET state = 'staged'")              # a definite refusal: sendable again, the binding stays
    upd("UPDATE basht_files SET state = 'sent'")
    upd("UPDATE basht_files SET state = 'deleted', deleted_at = now()")
    for sql in ("UPDATE basht_files SET state = 'staged', deleted_at = NULL", "UPDATE basht_files SET deleted_at = now() + interval '1 s'",
                "UPDATE basht_files SET extract = '{}'"):
        with pytest.raises(psycopg.errors.CheckViolation):
            upd(sql)
        with pytest.raises(psycopg.errors.CheckViolation):
            upd(sql, conn=accounts)  # the table owner (superuser) too


def test_an_account_delete_cascades_through_files_sends_and_threads(pg_app, accounts):
    t = thread(pg_app, OTHER)
    k = a_send(pg_app, OTHER, t)
    a_file(pg_app, OTHER, thread_id=t, client_msg_id=k, n=1, state="sent")
    accounts.execute("DELETE FROM accounts WHERE id = %s", (OTHER,))
    assert accounts.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0


def test_the_smoke_matrix_knows_the_table(pg_runtime_dsn, accounts):
    with psycopg.connect(pg_runtime_dsn, autocommit=True) as c:
        assert smoke._privilege_matrix(c) and smoke._rls_flags(c) and smoke._policies_filter_by_account_scope(c)  # noqa: SLF001


# ── the migration itself: idempotent, additive, shape, locks ─────────────────────────────────────────────────────────────────
def test_migration_applies_twice_and_by_hand_without_change():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            assert migrate(c)[-1] == "0009"
            assert migrate(c) == []
            before = _catalog(c)
            for _ in range(2):
                with c.transaction():
                    c.execute(SQL.read_bytes())
            assert _catalog(c) == before
    finally:
        next(gen, None)


def test_upgrade_from_0008_adds_one_table_changes_no_row_and_locks_only_briefly():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0008")
            c.execute("INSERT INTO accounts (id, display_name) VALUES (%s, 'owner')", (OWNER,))
            tid = uuid4()
            c.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 't')", (OWNER, tid))
            c.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256) VALUES (%s, %s, %s, %s)",
                      (OWNER, uuid4(), tid, b"\x02" * 32))
            c.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES (%s, %s, now())", (OWNER, tid))
            tables = [r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' "
                                              "AND relname <> 'schema_migrations' ORDER BY 1")]
            snap = {t: c.execute(f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x").fetchone()[0] for t in tables}
            with c.transaction(force_rollback=True):
                c.execute(SQL.read_bytes())
                held = set(c.execute("SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                                     "WHERE l.pid = pg_backend_pid() AND c.relname = ANY(%s)", (tables,)).fetchall())
            allowed = {(t, m) for t in ("accounts", "basht_threads", "basht_sends") for m in ("ShareRowExclusiveLock", "AccessShareLock")}
            assert held <= allowed, held
            assert migrate(c) == ["0009"]
            assert {t: c.execute(f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x").fetchone()[0] for t in tables} == snap
            assert c.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0  # no backfill
    finally:
        next(gen, None)


def test_a_busy_sends_table_makes_the_migration_fail_fast_instead_of_queueing():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c, psycopg.connect(dsn, autocommit=True) as blocker:
            _migrate_until(c, "0008")
            blocker.execute("BEGIN")
            blocker.execute("LOCK TABLE basht_sends IN ROW EXCLUSIVE MODE")  # a send in flight
            c.execute("SET statement_timeout = '20s'")
            started = time.monotonic()
            with pytest.raises(psycopg.errors.LockNotAvailable):
                migrate(c)
            assert time.monotonic() - started < 15
            blocker.execute("ROLLBACK")
            assert c.execute("SELECT to_regclass('basht_files')").fetchone()[0] is None
            assert migrate(c) == ["0009"]
    finally:
        next(gen, None)


def test_a_differently_shaped_table_of_the_same_name_is_refused_and_nothing_is_left_behind():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0008")
            c.execute("CREATE TABLE basht_files (id uuid PRIMARY KEY)")
            with pytest.raises(psycopg.Error):  # whichever statement notices first (an index on a missing column, the shape check)
                migrate(c)
            assert c.execute("SELECT to_regprocedure('basht_files_transition()')").fetchone() == (None,)
            assert c.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == "0008"
    finally:
        next(gen, None)


@pytest.mark.parametrize("tamper,match", [
    ("ALTER TABLE basht_files ADD COLUMN note text", "unexpected shape"),
    ("ALTER TABLE basht_files ALTER COLUMN name DROP NOT NULL", "unexpected shape"),
    ("ALTER TABLE basht_files DROP CONSTRAINT basht_files_binding", "without its constraints"),
    ("ALTER TABLE basht_files DROP CONSTRAINT basht_files_engine_key", "without its constraints"),
    # repaired, not refused: the file itself re-creates what IF NOT EXISTS / ALTER … FORCE puts back
    ("DROP INDEX basht_files_message", None),
    ("ALTER TABLE basht_files NO FORCE ROW LEVEL SECURITY", None),
])
def test_a_tampered_table_is_refused_by_the_shape_check_or_repaired(tamper, match):
    """Every statement would succeed on this table (IF NOT EXISTS skips it): only the final checks can tell."""
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0008")
            with c.transaction():
                c.execute(SQL.read_bytes())  # applied by hand, NOT recorded
                c.execute(tamper)
            if match is None:
                assert migrate(c) == ["0009"]
                assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE relname = 'basht_files'").fetchone()[0] is True
                assert c.execute("SELECT to_regclass('basht_files_message')").fetchone()[0] is not None
                return
            with pytest.raises(psycopg.errors.RaiseException, match=match):
                migrate(c)
            assert c.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == "0008"
    finally:
        next(gen, None)
