"""Support for the HQ control-plane tests (tests/test_hq_*.py).

Each test gets its OWN database, copied from a template that has the app track AND the HQ track applied (CREATE DATABASE ...
TEMPLATE): hash chains, rate limits and seeds never leak between tests, and the shared `pg_dsn` database of the existing suite is
never touched. The API runs as a LOGIN that is merely a member of safwan_app (what production uses), so RLS and grants apply.
Import the fixtures into a test module with `from tests.hq_support import *  # noqa: F403`.
"""
from __future__ import annotations

import json
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from app.db.migrate import migrate
from app.hq.auth import Principal, gw_sign
from app.hq.db import hq_transaction
from app.hq.migrate import migrate_hq
from app.service_auth import sign
from tests import pg_support

SVC_SECRET = "hq-test-bff-secret-0123456789abcdef-0123456789"
TDA_SECRET = "hq-test-td-a-secret-0123456789abcdef-012345678"
TDB_SECRET = "hq-test-td-b-secret-0123456789abcdef-012345678"
OWNER_ACCOUNT = UUID("33333333-3333-4333-8333-333333333333")
GATEWAY_OF = {"main": "TD-A", "mizan": "TD-A", "mimar": "TD-A", "rawaj": "TD-A", "ibdaa": "TD-A", "miyar": "TD-B", "haseen": "TD-B"}
SECRET_OF = {"TD-A": TDA_SECRET, "TD-B": TDB_SECRET}
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


@dataclass(frozen=True)
class HQDatabase:
    owner_dsn: str      # superuser: arranges / inspects state, bypassing RLS on purpose
    runtime_dsn: str    # LOGIN member of safwan_app: what the API uses


@pytest.fixture(scope="session")
def hq_template() -> Iterator[str]:
    base = pg_support.admin_url()
    name = "hq_tpl_" + secrets.token_hex(5)
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    with psycopg.connect(make_conninfo(base, dbname=name), autocommit=True) as conn:
        migrate(conn)
        migrate_hq(conn)
    yield name
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def hq_login(hq_template) -> Iterator[tuple[str, str]]:
    base = pg_support.admin_url()
    name, password = "hq_login_" + secrets.token_hex(4), secrets.token_hex(12)
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {name} LOGIN PASSWORD '{password}' IN ROLE safwan_app NOSUPERUSER NOBYPASSRLS")
    yield name, password
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f"DROP ROLE IF EXISTS {name}")


@pytest.fixture
def hq_db(hq_template, hq_login) -> Iterator[HQDatabase]:
    base = pg_support.admin_url()
    name = "hq_t_" + secrets.token_hex(6)
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}" TEMPLATE "{hq_template}"')
    try:
        yield HQDatabase(make_conninfo(base, dbname=name),
                         make_conninfo(base, dbname=name, user=hq_login[0], password=hq_login[1]))
    finally:
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def owner_sql(hq_db) -> Iterator[psycopg.Connection]:
    conn = psycopg.connect(hq_db.owner_dsn, autocommit=True)
    yield conn
    conn.close()


@pytest.fixture
def hq_env(monkeypatch, hq_db) -> HQDatabase:
    monkeypatch.setenv("HQ_CONTROL_PLANE_ENABLED", "1")
    monkeypatch.setenv("APP_DATABASE_URL", hq_db.runtime_dsn)
    monkeypatch.setenv("SERVICE_AUTH_SECRET", SVC_SECRET)
    monkeypatch.setenv("HQ_GATEWAY_TDA_SECRET", TDA_SECRET)
    monkeypatch.setenv("HQ_GATEWAY_TDB_SECRET", TDB_SECRET)
    for var in ("SERVICE_NONCE_STORE", "SERVICE_AUTH_SECRET_PREVIOUS", "BROWSER_SERVICE_TOKEN",
                "HQ_GATEWAY_TDA_SECRET_PREVIOUS", "HQ_GATEWAY_TDB_SECRET_PREVIOUS"):
        monkeypatch.delenv(var, raising=False)
    return hq_db


def make_app() -> FastAPI:
    from app.hq.router import router

    application = FastAPI()
    application.include_router(router)
    return application


class HQClient:
    """Signs requests exactly as the BFF (owner) and the two gateways would."""

    def __init__(self, client: TestClient) -> None:
        self.c = client

    @staticmethod
    def _body(body) -> bytes:
        return b"" if body is None else json.dumps(body).encode()

    def owner(self, path: str, body=None, method: str = "POST", account: UUID | None = OWNER_ACCOUNT):
        raw, ts, nonce = self._body(body), int(time.time()), secrets.token_urlsafe(24)
        acct = str(account) if account else None
        headers = {"x-svc-ts": str(ts), "x-svc-nonce": nonce,
                   "x-svc-sig": sign(SVC_SECRET.encode(), method, path, ts, nonce, raw, acct), "content-type": "application/json"}
        if acct:
            headers["x-svc-acct"] = acct
        return self.c.request(method, path, content=raw, headers=headers)

    def agent(self, agent: str, path: str, body=None, method: str = "POST", gw: str | None = None, secret: str | None = None,
              nonce: str | None = None, ts: int | None = None):
        gw = gw or GATEWAY_OF.get(agent, "TD-A")
        raw, ts, nonce = self._body(body), ts or int(time.time()), nonce or secrets.token_urlsafe(24)
        sig = gw_sign((secret or SECRET_OF[gw]).encode(), gw, method, path, ts, nonce, raw, agent)
        return self.c.request(method, path, content=raw, headers={"x-hq-gw": gw, "x-hq-agent": agent, "x-hq-ts": str(ts),
                                                                   "x-hq-nonce": nonce, "x-hq-sig": sig,
                                                                   "content-type": "application/json"})


@pytest.fixture
def hq(hq_env) -> HQClient:
    return HQClient(TestClient(make_app()))


P = "/internal/v1/hq"


def ok(resp, status: int = 200) -> dict:
    assert resp.status_code == status, (resp.status_code, resp.text)
    return resp.json()


def code(resp) -> str:
    return resp.json()["detail"]["code"]


def seed(hq: HQClient, tenants=("alpha", "beta"), active=("mizan", "mimar", "rawaj", "miyar", "haseen"),
         access: dict | None = None) -> None:
    """Two tenants; the named agents active; default access: mizan+mimar write on alpha only, rawaj write on beta,
    main write on both, overseers read on both."""
    for t in tenants:
        ok(hq.owner(f"{P}/tenants", {"tenant_id": t, "display_name": t.title()}))
    for a in active:
        ok(hq.owner(f"{P}/agents/readiness", {"agent_id": a, "readiness": "active"}))
    access = access if access is not None else {
        ("main", "alpha"): "write", ("main", "beta"): "write", ("mizan", "alpha"): "write", ("mimar", "alpha"): "write",
        ("rawaj", "beta"): "write", ("miyar", "alpha"): "read", ("miyar", "beta"): "read",
        ("haseen", "alpha"): "read", ("haseen", "beta"): "read"}
    for (a, t), level in access.items():
        ok(hq.owner(f"{P}/tenants/access", {"agent_id": a, "tenant_id": t, "access": level}))


def new_task(hq: HQClient, tenant: str = "alpha", assignee: str | None = "mizan", title: str = "Quarterly VAT", key: str | None = None,
             by: str | None = None, parent: str | None = None) -> dict:
    body = {"tenant_id": tenant, "title": title, "idempotency_key": key or ("k-" + uuid4().hex), "assignee": assignee}
    if parent:
        body["parent_task_id"] = parent
    resp = hq.agent(by, f"{P}/tasks", body) if by else hq.owner(f"{P}/tasks", body)
    return ok(resp)["task"]


def start(hq: HQClient, task: dict, tenant: str = "alpha") -> None:
    ok(hq.owner(f"{P}/tasks/transition", {"tenant_id": tenant, "task_id": task["task_id"], "to_state": "in_progress"}))


def grant(hq: HQClient, grantee: str, ops: list[str], tenant: str = "alpha", ttl: int = 3600, task_ids=()) -> dict:
    return ok(hq.owner(f"{P}/grants", {"tenant_id": tenant, "grantee": grantee, "operations": ops, "ttl_seconds": ttl,
                                        "task_ids": list(task_ids)}))


@contextmanager
def as_principal(dsn: str, principal: Principal) -> Iterator[psycopg.Connection]:
    conn = psycopg.connect(dsn, autocommit=True)
    try:
        with hq_transaction(conn, principal):
            yield conn
    finally:
        conn.close()


OWNER = Principal(kind="owner", account_id=OWNER_ACCOUNT)


def agent_principal(agent: str) -> Principal:
    return Principal(kind="agent", gateway=GATEWAY_OF[agent], agent_id=agent)


__all__ = ["hq_template", "hq_login", "hq_db", "owner_sql", "hq_env", "hq", "HQClient", "HQDatabase", "P", "ok", "code", "seed",
           "new_task", "start", "grant", "as_principal", "OWNER", "agent_principal", "make_app", "DIGEST_A", "DIGEST_B",
           "SVC_SECRET", "TDA_SECRET", "TDB_SECRET", "OWNER_ACCOUNT", "GATEWAY_OF"]
