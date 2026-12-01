"""Owner review point 1: the HQ migration track can never collide with the app track (B4's 0007 and later).

HQ lives in schema `hq`, its files in migrations_hq/, its versions in hq.schema_migrations; the app runner and its files are
untouched. P2 Track C: B4's REAL `0007_basht_threads.sql` is on main now; these tests apply it before AND after the HQ track
(and a simulated next app batch after HQ), roll HQ back independently with B4 data in place, and pin that HQ adds nothing to the
security properties of `public` (compared with the same app track without HQ).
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
APP_VERSIONS = [m.version for m in discover()]                     # the real app track (B4's 0007 is on main since 5809481)
B4_VERSION = "0007"                                                # P2-B4-2: migrations/0007_basht_threads.sql
NEXT_APP = f"{len(APP_VERSIONS) + 1:04d}"                          # whatever number the app track takes next
NEXT_APP_SQL = """-- simulated next app-track batch (additive, public only), to keep the property for every future app number
CREATE TABLE app_next_batch (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, note text);
"""


@pytest.fixture
def fresh_db():
    gen = pg_support.fresh_database(pg_support.admin_url())
    dsn = next(gen)
    yield dsn
    next(gen, None)


def _app_dir(tmp_path: Path, name: str, *, upto: str | None = None, extra: str | None = None) -> Path:
    d = tmp_path / name
    d.mkdir()
    for f in MIGRATIONS_DIR.glob("*.sql"):
        if upto is None or f.name[:4] <= upto:
            shutil.copy(f, d / f.name)
    if extra:
        (d / f"{NEXT_APP}_simulated_next_batch.sql").write_text(extra)
    return d


@pytest.fixture
def app_dir_before_b4(tmp_path: Path) -> Path:
    return _app_dir(tmp_path, "before_b4", upto="0006")


@pytest.fixture
def app_dir_with_next(tmp_path: Path) -> Path:
    return _app_dir(tmp_path, "with_next", extra=NEXT_APP_SQL)


def _b4_and_hq_present(conn) -> bool:
    return conn.execute("SELECT to_regclass('public.basht_threads') IS NOT NULL AND to_regclass('public.basht_sends') IS NOT NULL"
                        " AND to_regclass('hq.tasks') IS NOT NULL AND to_regclass('hq.effects') IS NOT NULL").fetchone()[0]


def test_hq_files_never_enter_the_app_track():
    assert APP_VERSIONS == [f"{i:04d}" for i in range(1, len(APP_VERSIONS) + 1)]
    assert B4_VERSION in APP_VERSIONS and any(m.filename == "0007_basht_threads.sql" for m in discover())
    assert not any("hq" in m.filename for m in discover())
    assert HQ_MIGRATIONS_DIR != MIGRATIONS_DIR and HQ_MIGRATIONS_DIR.parent == MIGRATIONS_DIR.parent
    assert HQ_VERSIONS == [f"{i:04d}" for i in range(1, len(HQ_VERSIONS) + 1)]  # its own contiguous sequence
    for m in discover(HQ_MIGRATIONS_DIR):  # HQ never references a public object (no cross-track dependency in either direction)
        code_only = re.sub(r"--[^\n]*", "", m.sql)
        assert "public." not in code_only.lower()
        assert not re.search(r"\breferences\s+(?!hq\.)", code_only, re.I)
        assert "basht_threads" not in code_only and "basht_sends" not in code_only
    for m in discover():  # and the app track (B4 included) never references hq
        code_only = re.sub(r"--[^\n]*", "", m.sql)
        assert not re.search(r"\bhq\.", code_only), m.filename


def test_real_b4_0007_before_hq_then_hq(fresh_db):
    """Order 1 (what main has now): the app track incl. B4's real 0007, then the HQ track."""
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        assert migrate(conn) == APP_VERSIONS and APP_VERSIONS[-1] >= B4_VERSION
        assert migrate_hq(conn) == HQ_VERSIONS
        assert migrate(conn) == [] and migrate_hq(conn) == []
        app = [r[0] for r in conn.execute("SELECT version FROM public.schema_migrations ORDER BY 1")]
        assert app == APP_VERSIONS and applied_hq(conn) == HQ_VERSIONS and _b4_and_hq_present(conn)


def test_hq_before_real_b4_then_b4_lands(fresh_db, app_dir_before_b4):
    """Order 2: a database at app 0006 gets the HQ track first, then B4's real 0007 lands: no renumbering, no conflict."""
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        assert migrate(conn, app_dir_before_b4) == [f"{i:04d}" for i in range(1, 7)]
        assert migrate_hq(conn) == HQ_VERSIONS
        assert migrate(conn) == [v for v in APP_VERSIONS if v >= B4_VERSION]
        assert migrate_hq(conn) == [] and migrate(conn) == []
        assert _b4_and_hq_present(conn)


def test_the_next_app_migration_lands_after_hq_too(fresh_db, app_dir_with_next):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        migrate(conn)
        migrate_hq(conn)
        assert migrate(conn, app_dir_with_next) == [NEXT_APP]
        assert migrate_hq(conn) == []


def test_b4_threads_work_with_the_hq_track_installed(fresh_db):
    """B4's own invariants (legacy row bound to the owner, FK, RLS) are unaffected by schema hq."""
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        migrate(conn)
        migrate_hq(conn)
        acct = conn.execute("INSERT INTO accounts (display_name) VALUES ('owner') RETURNING id").fetchone()[0]
        conn.execute("INSERT INTO basht_threads (account_id, id, title) VALUES (%s, gen_random_uuid(), 't')", (acct,))
        assert conn.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 1
        rollback_hq(conn, confirm=True)
        assert conn.execute("SELECT count(*) FROM basht_threads").fetchone()[0] == 1


def test_hq_refuses_to_run_before_the_app_track(fresh_db):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        with pytest.raises(MigrationError, match="app track must be applied first"):
            migrate_hq(conn)


def test_independent_rollback_drops_only_hq(fresh_db):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        migrate(conn)
        migrate_hq(conn)
        conn.execute("INSERT INTO accounts (display_name) VALUES ('kept')")
        with pytest.raises(MigrationError, match="confirmation"):
            rollback_hq(conn, confirm=False)
        rollback_hq(conn, confirm=True)
        assert conn.execute("SELECT to_regnamespace('hq')").fetchone()[0] is None
        assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 1
        assert migrate(conn) == []  # app track untouched and still up to date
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


def test_hq_does_not_change_the_public_security_properties(hq_db, owner_sql, fresh_db):
    q = lambda sql: owner_sql.execute(sql).fetchall()  # noqa: E731
    defs_sql = "SELECT proname FROM pg_proc WHERE prosecdef AND pronamespace = 'public'::regnamespace ORDER BY 1"
    public_defs = [d[0] for d in q(defs_sql)]
    with psycopg.connect(fresh_db, autocommit=True) as app_only:   # the same app track WITHOUT hq: HQ adds no public definer
        migrate(app_only)
        assert public_defs == [d[0] for d in app_only.execute(defs_sql).fetchall()]
    assert {"auth_claim_nonce", "auth_ensure_owner", "auth_passkey_lookup", "auth_passkey_used", "auth_resolve_session",
            "basht_is_owner", "basht_owner_account"} <= set(public_defs)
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


def test_upgrade_from_0007_to_latest_preserves_data(fresh_db, tmp_path):
    """Phase 3 upgrade path: a database at HQ 0007 with live data takes 0008 (quota sentinel), 0009 (search meter) and 0010
    (delegation / dispatcher / reports) in place;
    existing rows survive, the new seeds land, and a second run is a no-op."""
    old = tmp_path / "hq0007"
    old.mkdir()
    for f in sorted(HQ_MIGRATIONS_DIR.glob("*.sql")):
        if f.name[:4] <= "0007":
            (old / f.name).write_text(f.read_text())
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        migrate(conn)
        assert migrate_hq(conn, old)[-1] == "0007"
        conn.execute("INSERT INTO hq.tenants (tenant_id, display_name) VALUES ('upgrade-t', 'Upgrade tenant')")
        before = conn.execute("SELECT count(*) FROM hq.audit_events").fetchone()[0]
        assert migrate_hq(conn) == [v for v in HQ_VERSIONS if v > "0007"] and "0010" in HQ_VERSIONS
        assert conn.execute("SELECT count(*) FROM hq.tenants WHERE tenant_id = 'upgrade-t'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM hq.audit_events").fetchone()[0] >= before
        assert conn.execute("SELECT pool_id FROM hq.quota_pools WHERE NOT allowed").fetchall() == [("P3",)]
        assert conn.execute("SELECT class FROM hq.quota_agent_classes WHERE agent_id = 'main'").fetchone()[0] == "C0"
        assert conn.execute("SELECT value FROM hq.limits WHERE name = 'search_queries_per_agent_per_day'").fetchone()[0] == 150
        assert conn.execute("SELECT to_regclass('hq.task_dispatches'), to_regclass('hq.task_reports')").fetchone() == ("hq.task_dispatches", "hq.task_reports")
        assert migrate_hq(conn) == []
