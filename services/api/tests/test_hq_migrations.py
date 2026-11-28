"""Owner review point 1: the HQ migration track can never collide with the app track (B4's 0007 and later).

HQ lives in schema `hq`, its files in migrations_hq/, its versions in hq.schema_migrations; the app runner and its files are
untouched. These tests simulate B4 landing `0007` before AND after HQ, roll HQ back independently, and pin the security properties
the existing suite pins for `public`.
"""
import re
import shutil
from pathlib import Path

import psycopg
import pytest

from app.db.connection import connect_runtime
from app.db.migrate import MIGRATIONS_DIR, MigrationError, discover, migrate
from app.hq.migrate import HQ_MIGRATIONS_DIR, applied_hq, migrate_hq, rollback_hq
from tests import pg_support
from tests.hq_support import *  # noqa: F403

HQ_VERSIONS = [m.version for m in discover(HQ_MIGRATIONS_DIR)]  # 0001, 0002, ... (its own contiguous sequence)
B4_SQL = """-- simulated P2-B4 (B02 independent conversations): additive app-track migration
CREATE TABLE app_threads (
  account_id uuid NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  thread_id  text NOT NULL CHECK (thread_id ~ '^[a-z0-9][a-z0-9-]{2,63}$'),
  agent_id   text NOT NULL DEFAULT 'main',
  session_key text GENERATED ALWAYS AS ('agent:' || agent_id || ':app:' || thread_id) STORED,
  PRIMARY KEY (account_id, thread_id)
);
"""


@pytest.fixture
def fresh_db():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    yield dsn
    next(gen, None)


@pytest.fixture
def app_dir_with_b4(tmp_path: Path) -> Path:
    d = tmp_path / "migrations"
    d.mkdir()
    for f in MIGRATIONS_DIR.glob("*.sql"):
        shutil.copy(f, d / f.name)
    (d / "0007_b4_independent_threads.sql").write_text(B4_SQL)
    return d


def test_hq_files_never_enter_the_app_track():
    app_versions = [m.version for m in discover()]
    assert app_versions == [f"{i:04d}" for i in range(1, len(app_versions) + 1)]
    assert not any("hq" in m.filename for m in discover())
    assert HQ_MIGRATIONS_DIR != MIGRATIONS_DIR and HQ_MIGRATIONS_DIR.parent == MIGRATIONS_DIR.parent
    assert HQ_VERSIONS[:2] == ["0001", "0002"]  # its own contiguous sequence; R1.1 added 0002 without touching 0001
    for m in discover(HQ_MIGRATIONS_DIR):  # HQ never references a public object (no cross-track dependency in either direction)
        code_only = re.sub(r"--[^\n]*", "", m.sql)
        assert "public." not in code_only.lower()
        assert not re.search(r"\breferences\s+(?!hq\.)", code_only, re.I)


def test_b4_0007_before_hq_then_hq(fresh_db, app_dir_with_b4):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        assert migrate(conn, app_dir_with_b4)[-1] == "0007"
        assert migrate_hq(conn) == HQ_VERSIONS
        assert migrate(conn, app_dir_with_b4) == [] and migrate_hq(conn) == []
        app = [r[0] for r in conn.execute("SELECT version FROM public.schema_migrations ORDER BY 1")]
        assert app[-1] == "0007" and applied_hq(conn) == HQ_VERSIONS


def test_hq_before_b4_then_b4_lands(fresh_db, app_dir_with_b4):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        migrate(conn)                           # today's app track (0001..0006)
        assert migrate_hq(conn) == HQ_VERSIONS
        assert migrate(conn, app_dir_with_b4) == ["0007"]  # B4 ships later: no renumbering, no conflict
        assert migrate_hq(conn) == []
        assert conn.execute("SELECT to_regclass('public.app_threads') IS NOT NULL AND to_regclass('hq.tasks') IS NOT NULL").fetchone()[0]


def test_hq_refuses_to_run_before_the_app_track(fresh_db):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        with pytest.raises(MigrationError, match="app track must be applied first"):
            migrate_hq(conn)


def test_independent_rollback_drops_only_hq(fresh_db, app_dir_with_b4):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        migrate(conn, app_dir_with_b4)
        migrate_hq(conn)
        conn.execute("INSERT INTO accounts (display_name) VALUES ('kept')")
        with pytest.raises(MigrationError, match="confirmation"):
            rollback_hq(conn, confirm=False)
        rollback_hq(conn, confirm=True)
        assert conn.execute("SELECT to_regnamespace('hq')").fetchone()[0] is None
        assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 1
        assert migrate(conn, app_dir_with_b4) == []  # app track untouched and still up to date
        assert migrate_hq(conn) == HQ_VERSIONS          # and HQ can be re-applied from scratch


def test_hq_checksum_and_ahead_of_build_are_refused(fresh_db, tmp_path):
    d = tmp_path / "hq"
    d.mkdir()
    for f in HQ_MIGRATIONS_DIR.glob("*.sql"):
        shutil.copy(f, d / f.name)
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        migrate(conn)
        migrate_hq(conn, d)
        (d / "0001_hq_control_plane.sql").write_text((d / "0001_hq_control_plane.sql").read_text() + "\n-- edited\n")
        with pytest.raises(MigrationError, match="modified after being applied"):
            migrate_hq(conn, d)
        conn.execute("INSERT INTO hq.schema_migrations (version, filename, checksum) VALUES ('0099', 'x.sql', 'x')")
        with pytest.raises(MigrationError, match="missing from this build"):
            migrate_hq(conn)


def test_hq_does_not_change_the_public_security_properties(hq_db, owner_sql):
    q = lambda sql: owner_sql.execute(sql).fetchall()  # noqa: E731
    public_defs = q("SELECT proname FROM pg_proc WHERE prosecdef AND pronamespace = 'public'::regnamespace ORDER BY 1")
    assert [d[0] for d in public_defs] == ["auth_claim_nonce", "auth_ensure_owner", "auth_passkey_lookup", "auth_passkey_used",
                                           "auth_resolve_session"]
    hq_defs = q("SELECT proname, proconfig FROM pg_proc WHERE prosecdef AND pronamespace = 'hq'::regnamespace ORDER BY 1")
    assert len(hq_defs) >= 10
    for name, cfg in hq_defs:
        paths = [c for c in (cfg or []) if c.startswith("search_path=")]
        parts = [x.strip() for x in paths[0].split("=", 1)[1].split(",")]
        assert parts == ["pg_catalog", "pg_temp"], name
    # PUBLIC can execute nothing in hq; the runtime role cannot create anything there
    assert q("SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'hq'::regnamespace"
             " AND has_function_privilege('public', p.oid, 'execute')") == [(0,)]
    assert q("SELECT has_schema_privilege('safwan_app', 'hq', 'CREATE'), has_schema_privilege('public', 'hq', 'USAGE')") == [(False, False)]
    assert q("SELECT has_function_privilege('safwan_app', 'hq.alert_insert(text,text,text,text,jsonb,text,uuid,boolean)', 'execute')") == [(False,)]
    for table in ("audit_events", "oversight_alerts", "oversight_alert_acks", "oversight_holds", "task_events", "usage_samples"):
        for priv in ("UPDATE", "DELETE", "TRUNCATE"):
            assert q(f"SELECT has_table_privilege('safwan_app', 'hq.{table}', '{priv}')") == [(False,)], (table, priv)
    for table in ("audit_events", "oversight_alerts", "oversight_holds"):
        assert q(f"SELECT has_table_privilege('safwan_app', 'hq.{table}', 'INSERT')") == [(False,)], table
    rls = q("SELECT relname FROM pg_class WHERE relnamespace = 'hq'::regnamespace AND relkind = 'r' AND NOT relrowsecurity"
            " ORDER BY 1")
    assert rls == [("schema_migrations",)]  # every HQ table but the version table has RLS; safwan_app cannot read that one
    assert q("SELECT has_table_privilege('safwan_app', 'hq.schema_migrations', 'SELECT')") == [(False,)]


def test_definer_bodies_qualify_every_hq_relation(owner_sql):
    tables = {r[0] for r in owner_sql.execute("SELECT relname FROM pg_class WHERE relnamespace = 'hq'::regnamespace AND relkind = 'r'")}
    for name, body in owner_sql.execute("SELECT proname, lower(prosrc) FROM pg_proc WHERE prosecdef AND pronamespace = 'hq'::regnamespace"):
        for m in re.finditer(r"\b(from|join|into|update|delete\s+from)\s+([a-z_.]+)", body):
            assert m.group(2) not in tables, f"{name} references {m.group(2)} without the hq. qualifier"


def test_production_privilege_check_still_accepts_the_runtime_login(hq_db):
    """The existing fail-closed guard (connect_runtime production=True) must keep accepting the real runtime login with HQ
    installed: HQ adds no role membership, no CREATE right and no ownership for it."""
    conn = connect_runtime(hq_db.runtime_dsn, production=True)
    conn.close()


def test_hq_runner_cli_refuses_without_owner_url(monkeypatch, capsys):
    from app.hq.migrate import main

    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    assert main([]) == 2
