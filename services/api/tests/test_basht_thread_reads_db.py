"""Migration 0008 (B6-2) on a real PostgreSQL (CI: 16 and 18): the owner's read state per conversation.

Every check runs as the restricted runtime role (`SET ROLE safwan_app`, RLS applies) unless it says it uses the owner/superuser
connection on purpose (to prove a guarantee holds even when RLS is bypassed)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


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


def mark(conn, account: UUID, tid: UUID, at: datetime) -> None:
    """The statement the API uses: insert, or move forward."""
    with owner_transaction(conn, account):
        conn.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES (%s, %s, %s) "
                     "ON CONFLICT (thread_id) DO UPDATE SET last_read_at = GREATEST(basht_thread_reads.last_read_at, EXCLUDED.last_read_at)",
                     (account, tid, at))


def read_at(conn, tid: UUID):
    r = conn.execute("SELECT last_read_at FROM basht_thread_reads WHERE thread_id = %s", (tid,)).fetchone()
    return r[0] if r else None


# ── structure ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_rls_force_and_exact_runtime_privileges(pg_app, accounts):
    t = "basht_thread_reads"
    assert accounts.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s", (t,)).fetchone() == (True, True)
    for p in ("DELETE", "TRUNCATE", "UPDATE", "REFERENCES", "TRIGGER"):  # UPDATE is column-level only
        assert pg_app.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, p)).fetchone()[0] is False, p
    for p in ("SELECT", "INSERT"):
        assert pg_app.execute("SELECT has_table_privilege(current_user, %s, %s)", (t, p)).fetchone()[0] is True, p
    cols = {c for (c,) in pg_app.execute("SELECT column_name FROM information_schema.columns WHERE table_name = %s", (t,)).fetchall()
            if pg_app.execute("SELECT has_column_privilege(current_user, %s, %s, 'UPDATE')", (t, c)).fetchone()[0]}
    assert cols == {"last_read_at", "updated_at"}
    assert smoke._privilege_matrix(pg_app) and smoke._rls_flags(pg_app) and smoke._policies_filter_by_account_scope(pg_app)


def test_runtime_cannot_change_identity_columns_or_delete(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    mark(pg_app, OWNER, tid, T0)
    for sql, args in (("UPDATE basht_thread_reads SET thread_id = gen_random_uuid()", ()),
                      ("UPDATE basht_thread_reads SET account_id = %s", (OTHER,)),
                      ("DELETE FROM basht_thread_reads", ())):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), owner_transaction(pg_app, OWNER):
            pg_app.execute(sql, args)
    assert read_at(accounts, tid) == T0


# ── account isolation ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_another_account_reads_updates_and_inserts_nothing(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    mark(pg_app, OWNER, tid, T0)
    with owner_transaction(pg_app, OTHER):
        assert pg_app.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == 0
        assert pg_app.execute("UPDATE basht_thread_reads SET last_read_at = %s RETURNING 1", (T0 + timedelta(days=1),)).fetchall() == []
    # writing a row FOR the owner's account while acting as the other: RLS (WITH CHECK)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), owner_transaction(pg_app, OTHER):
        pg_app.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES (%s, %s, %s)", (OWNER, uuid4(), T0))
    # a row of its own account that points at the owner's conversation: the composite key refuses it (FK checks bypass RLS)
    unread = thread(pg_app, OWNER)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), owner_transaction(pg_app, OTHER):
        pg_app.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES (%s, %s, %s)", (OTHER, unread, T0))
    with pytest.raises(psycopg.errors.IntegrityError), owner_transaction(pg_app, OTHER):  # and over a row that exists: refused too
        pg_app.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES (%s, %s, %s)", (OTHER, tid, T0))
    assert read_at(accounts, tid) == T0 and read_at(accounts, unread) is None
    # and an unscoped session (no account) sees nothing at all
    assert pg_app.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == 0


def test_a_read_row_needs_its_conversation(pg_app, accounts):
    with pytest.raises(psycopg.errors.ForeignKeyViolation), owner_transaction(pg_app, OWNER):
        pg_app.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES (%s, %s, %s)", (OWNER, uuid4(), T0))


def test_one_row_per_conversation(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    mark(pg_app, OWNER, tid, T0)
    with pytest.raises(psycopg.errors.UniqueViolation), owner_transaction(pg_app, OWNER):
        pg_app.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES (%s, %s, %s)", (OWNER, tid, T0))


# ── GREATEST: a read never moves back ─────────────────────────────────────────────────────────────────────────────────────────
def test_an_older_write_never_moves_the_read_mark_back(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    mark(pg_app, OWNER, tid, T0 + timedelta(hours=2))
    updated = accounts.execute("SELECT updated_at FROM basht_thread_reads WHERE thread_id = %s", (tid,)).fetchone()[0]
    mark(pg_app, OWNER, tid, T0)  # the API's statement with an older time: GREATEST keeps the stored one
    assert read_at(accounts, tid) == T0 + timedelta(hours=2)
    with owner_transaction(pg_app, OWNER):  # a plain UPDATE with an older time too: the trigger keeps the stored one
        pg_app.execute("UPDATE basht_thread_reads SET last_read_at = %s WHERE thread_id = %s", (T0 - timedelta(days=9), tid))
    assert read_at(accounts, tid) == T0 + timedelta(hours=2)
    assert accounts.execute("SELECT updated_at FROM basht_thread_reads WHERE thread_id = %s", (tid,)).fetchone()[0] == updated  # untouched
    mark(pg_app, OWNER, tid, T0 + timedelta(hours=3))  # forward moves
    assert read_at(accounts, tid) == T0 + timedelta(hours=3)
    assert accounts.execute("SELECT updated_at > %s FROM basht_thread_reads WHERE thread_id = %s", (updated, tid)).fetchone()[0] is True
    # even the table owner / a superuser cannot move it back with a plain UPDATE: the trigger is on the table, not on the role
    accounts.execute("UPDATE basht_thread_reads SET last_read_at = %s WHERE thread_id = %s", (T0 - timedelta(days=1), tid))
    assert read_at(accounts, tid) == T0 + timedelta(hours=3)


def test_a_read_mark_cannot_be_in_the_future(pg_app, accounts):
    tid = thread(pg_app, OWNER)
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    with pytest.raises(psycopg.errors.CheckViolation), owner_transaction(pg_app, OWNER):
        pg_app.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) VALUES (%s, %s, %s)", (OWNER, tid, future))
    mark(pg_app, OWNER, tid, datetime.now(timezone.utc))
    with pytest.raises(psycopg.errors.CheckViolation), owner_transaction(pg_app, OWNER):
        pg_app.execute("UPDATE basht_thread_reads SET last_read_at = %s", (future,))


# ── cascade, consistent with 0007 ─────────────────────────────────────────────────────────────────────────────────────────────
def test_the_read_row_follows_its_conversation_and_its_account(pg_app, accounts):
    a, b = thread(pg_app, OWNER), thread(pg_app, OTHER)
    mark(pg_app, OWNER, a, T0)
    mark(pg_app, OTHER, b, T0)
    accounts.execute("DELETE FROM basht_threads WHERE id = %s", (a,))  # the runtime has no DELETE: the owner role proves the FK
    assert read_at(accounts, a) is None and read_at(accounts, b) == T0
    accounts.execute("DELETE FROM accounts WHERE id = %s", (OTHER,))   # an account delete cascades into both tables in one statement
    assert accounts.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == 0


# ── the migration itself: idempotent, additive, shape ────────────────────────────────────────────────────────────────────────
def test_migration_applies_twice_and_by_hand_without_change():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            assert "0008" in migrate(c)  # later migrations (0009+) follow it
            assert migrate(c) == []
            before = _catalog(c)
            sql = (MIGRATIONS_DIR / "0008_basht_thread_reads.sql").read_bytes()
            for _ in range(2):
                with c.transaction():
                    c.execute(sql)
            assert _catalog(c) == before
    finally:
        next(gen, None)


def test_upgrade_from_0007_adds_one_table_and_changes_no_existing_row():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0007")
            c.execute("INSERT INTO accounts (id, display_name) VALUES (%s, 'owner')", (OWNER,))
            c.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, %s, 't')", (OWNER, uuid4()))
            tables = [r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' "
                                              "AND relname <> 'schema_migrations' ORDER BY 1")]
            snap = {t: c.execute(f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x").fetchone()[0] for t in tables}
            sql = (MIGRATIONS_DIR / "0008_basht_thread_reads.sql").read_bytes()
            with c.transaction(force_rollback=True):
                c.execute(sql)
                held = set(c.execute("SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                                     "WHERE l.pid = pg_backend_pid() AND c.relname = ANY(%s)", (tables,)).fetchall())
            assert held <= {("accounts", "ShareRowExclusiveLock"), ("accounts", "AccessShareLock"),
                            ("basht_threads", "ShareRowExclusiveLock"), ("basht_threads", "AccessShareLock")}, held
            assert migrate(c)[0] == "0008"  # then any later ones
            assert {t: c.execute(f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x").fetchone()[0] for t in tables} == snap
            assert c.execute("SELECT count(*) FROM basht_thread_reads").fetchone()[0] == 0  # no backfill
    finally:
        next(gen, None)


def test_a_differently_shaped_table_of_the_same_name_is_refused_and_nothing_is_left_behind():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0007")
            c.execute("CREATE TABLE basht_thread_reads (id uuid PRIMARY KEY)")
            with pytest.raises(psycopg.Error):  # whichever statement notices first (an index on a missing column, the shape check)
                migrate(c)
            assert c.execute("SELECT to_regprocedure('basht_thread_reads_guard()')").fetchone() == (None,)
            assert c.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == "0007"
    finally:
        next(gen, None)


def test_a_table_with_an_extra_column_is_refused_by_the_shape_check():
    """Every statement would succeed on this table (IF NOT EXISTS skips it, its columns exist): only the final shape check can tell."""
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0007")
            with c.transaction():
                c.execute((MIGRATIONS_DIR / "0008_basht_thread_reads.sql").read_bytes())  # applied by hand, NOT recorded
                c.execute("ALTER TABLE basht_thread_reads ADD COLUMN note text")
            with pytest.raises(psycopg.errors.RaiseException, match="unexpected shape"):
                migrate(c)
            assert c.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == "0007"
    finally:
        next(gen, None)


def test_a_table_without_its_constraints_or_indexes_is_refused():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            _migrate_until(c, "0007")
            c.execute("CREATE TABLE basht_thread_reads (account_id uuid NOT NULL, thread_id uuid NOT NULL, last_read_at timestamptz NOT NULL, "
                      "updated_at timestamptz NOT NULL DEFAULT now())")
            c.execute("CREATE INDEX basht_thread_reads_account ON basht_thread_reads (account_id)")
            with pytest.raises(psycopg.errors.RaiseException, match="without its constraints"):
                migrate(c)
    finally:
        next(gen, None)
