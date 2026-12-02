"""The HQ migration track: an independent, auditable track next to the app track (app/db/migrate.py), never inside it.

Why a separate track (owner review point 1): the app track (`services/api/migrations/NNNN_*.sql`, table public.schema_migrations)
requires its versions to be contiguous from 0001 and refuses a database that holds versions the build does not know. The app's
Phase-2 batch B4 ("independent conversations") will add `0007`. Any HQ file in that directory would either collide with B4's
number or break contiguity, and reserving a range (0900..) is rejected by the runner itself. So:

  * HQ files live in `services/api/migrations_hq/NNNN_*.sql`, numbered from 0001 in THEIR OWN sequence;
  * they are recorded in `hq.schema_migrations` (schema `hq`), never in public.schema_migrations;
  * every HQ object lives in schema `hq`; no HQ object references `public`, and no app object references `hq`;
  * this runner reuses the app runner's `discover()` (same filename rule, same contiguity and checksum guarantees), with its own
    advisory lock, and requires the app track to have created `safwan_app` first (app 0001). The app runner is untouched.

    python -m app.hq.migrate            apply pending HQ migrations   (MIGRATION_DATABASE_URL, owner role)
    python -m app.hq.migrate status     list applied HQ versions
    python -m app.hq.migrate rollback --confirm-drop-hq   drop the whole HQ track (schema hq) - app data untouched
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg

from app.db.migrate import MigrationError, discover

HQ_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations_hq"
HQ_SCHEMA = "hq"
_LOCK_KEY = 7_262_024_102  # distinct from the app track's 7_262_024_101: the two runners never block or interleave each other


def _app_track_ready(conn: psycopg.Connection) -> bool:
    row = conn.execute(
        "SELECT to_regclass('public.schema_migrations') IS NOT NULL"
        " AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'safwan_app')"
    ).fetchone()
    if not (row and row[0]):
        return False
    return conn.execute("SELECT EXISTS (SELECT 1 FROM public.schema_migrations WHERE version = '0001')").fetchone()[0]


def migrate_hq(conn: psycopg.Connection, directory: Path = HQ_MIGRATIONS_DIR) -> list[str]:
    """Apply pending HQ migrations; return the versions applied. `conn` must be autocommit (owner role)."""
    migrations = discover(directory)
    conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
    try:
        if not _app_track_ready(conn):
            raise MigrationError("the app track must be applied first (app 0001 creates the safwan_app role)")
        with conn.transaction():
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {HQ_SCHEMA}")
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {HQ_SCHEMA}.schema_migrations ("
                " version text PRIMARY KEY, filename text NOT NULL, checksum text NOT NULL,"
                " applied_at timestamptz NOT NULL DEFAULT now())"
            )
        applied = {r[0]: r[1] for r in conn.execute(f"SELECT version, checksum FROM {HQ_SCHEMA}.schema_migrations").fetchall()}
        unknown = set(applied) - {m.version for m in migrations}
        if unknown:
            raise MigrationError(f"database has HQ migrations missing from this build: {sorted(unknown)}")
        done: list[str] = []
        for m in migrations:
            if m.version in applied:
                if applied[m.version] != m.checksum:
                    raise MigrationError(f"HQ migration {m.filename} was modified after being applied")
                continue
            with conn.transaction():
                conn.execute(m.sql.encode("utf-8"))
                conn.execute(
                    f"INSERT INTO {HQ_SCHEMA}.schema_migrations (version, filename, checksum) VALUES (%s, %s, %s)",
                    (m.version, m.filename, m.checksum),
                )
            done.append(m.version)
        return done
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))


def applied_hq(conn: psycopg.Connection) -> list[str]:
    if conn.execute(f"SELECT to_regclass('{HQ_SCHEMA}.schema_migrations')").fetchone()[0] is None:
        return []
    return [r[0] for r in conn.execute(f"SELECT version FROM {HQ_SCHEMA}.schema_migrations ORDER BY version").fetchall()]


def rollback_hq(conn: psycopg.Connection, *, confirm: bool) -> None:
    """Independent rollback of the WHOLE HQ track. Destroys HQ data only; app tables, roles and public.schema_migrations are
    untouched because nothing outside `hq` depends on it. Per-file down migrations are deliberately not offered (forward-fix
    policy, like the app track)."""
    if not confirm:
        raise MigrationError("refusing to drop the HQ track without explicit confirmation")
    conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
    try:
        with conn.transaction():
            conn.execute(f"DROP SCHEMA IF EXISTS {HQ_SCHEMA} CASCADE")
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    url = os.environ.get("MIGRATION_DATABASE_URL")
    if not url:
        print("MIGRATION_DATABASE_URL is required (owner role). Refusing to use DATABASE_URL.", file=sys.stderr)
        return 2
    try:
        with psycopg.connect(url, autocommit=True, connect_timeout=10) as conn:
            if args[:1] == ["status"]:
                print("hq applied: " + (", ".join(applied_hq(conn)) or "none"))
                return 0
            if args[:1] == ["rollback"]:
                rollback_hq(conn, confirm="--confirm-drop-hq" in args)
                print("hq track dropped")
                return 0
            applied = migrate_hq(conn)
    except (MigrationError, psycopg.Error) as exc:
        print(f"hq migration failed: {type(exc).__name__}", file=sys.stderr)  # no DSN/driver detail in output
        return 1
    print("hq applied: " + (", ".join(applied) if applied else "nothing (up to date)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
