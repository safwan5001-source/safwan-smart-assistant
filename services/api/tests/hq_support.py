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
from app.hq.auth import Principal, broker_sign, dispatcher_sign, gw_agent_sign, gw_sign
from app.hq.db import hq_transaction
from app.hq.migrate import migrate_hq
from app.service_auth import sign
from tests import pg_support

SVC_SECRET = "hq-test-bff-secret-0123456789abcdef-0123456789"
TDA_SECRET = "hq-test-td-a-secret-0123456789abcdef-012345678"
TDB_SECRET = "hq-test-td-b-secret-0123456789abcdef-012345678"
BROKER_SECRET = "hq-test-broker-secret-0123456789abcdef-0123456"
DISPATCHER_SECRET = "hq-test-dispatcher-secret-0123456789abcdef-01"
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
    monkeypatch.setenv("HQ_BROKER_SECRET", BROKER_SECRET)
    monkeypatch.setenv("HQ_DISPATCHER_SECRET", DISPATCHER_SECRET)
    for var in ("SERVICE_NONCE_STORE", "SERVICE_AUTH_SECRET_PREVIOUS", "BROWSER_SERVICE_TOKEN",
                "HQ_GATEWAY_TDA_SECRET_PREVIOUS", "HQ_GATEWAY_TDB_SECRET_PREVIOUS", "HQ_BROKER_SECRET_PREVIOUS", "HQ_DISPATCHER_SECRET_PREVIOUS", "HQ_TDA_KEY_MODE"):
        monkeypatch.delenv(var, raising=False)
    import os
    for var in [v for v in os.environ if v.startswith("HQ_GATEWAY_TDA_SECRET_")]:   # P2-C per-agent sub-keys: none by default
        monkeypatch.delenv(var, raising=False)
    return hq_db


def make_app() -> FastAPI:
    from app.hq.router import router

    application = FastAPI()
    application.include_router(router)
    return application


class HQClient:
    """Signs requests exactly as the BFF (owner), the two gateways and the broker would.

    R1.2: gateway / broker calls on tenant data need the agent's live session binding. With `auto_session` (default) the client
    simulates the control plane waking the agent: for a body naming a tenant AND a task it first binds a fresh `hook:hq:` key
    for (agent, task) as the owner (only succeeds for the task's assignee with tenant access) and sends it; for a body naming
    only a tenant it reuses the agent's latest key in that tenant. It never injects for `main`, for bodies without a tenant, or
    when the body already has `session_key`. Tests of the binding rules themselves pass auto_session=False."""

    def __init__(self, client: TestClient) -> None:
        self.c = client
        self.keys: dict[tuple[str, str, str], str] = {}

    def remember(self, agent: str, tenant: str, task: str, key: str) -> None:
        self.keys[(agent, tenant, str(task))] = key

    def _auto_session(self, agent: str, path: str, body):
        if agent == "main" or path.removeprefix(P) not in BOUND_PATHS or not isinstance(body, dict) or "session_key" in body \
                or body.get("tenant_id") is None:
            return body
        tenant, task = body["tenant_id"], body.get("task_id")
        if task is not None:
            key = self.keys.get((agent, tenant, str(task)))
            if key is None:
                key = "hook:hq:auto-" + uuid4().hex[:12]
                r = self.owner(f"{P}/sessions/bind", {"agent_id": agent, "session_key": key, "tenant_id": tenant, "task_id": task})
                if r.status_code != 200:
                    return body
                self.remember(agent, tenant, task, key)
            return {**body, "session_key": key}
        for (a, t, _), key in reversed(list(self.keys.items())):
            if a == agent and t == tenant:
                return {**body, "session_key": key}
        return body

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
              nonce: str | None = None, ts: int | None = None, auto_session: bool = True, agent_secret: str | None = None):
        """`agent_secret`: sign with a TD-A agent's OWN sub-key (HQ_GATEWAY_TDA_SECRET_<AGENT>, P2-C item 4) instead of the
        gateway key; the headers stay the gateway's."""
        if auto_session:
            body = self._auto_session(agent, path, body)
        gw = gw or GATEWAY_OF.get(agent, "TD-A")
        raw, ts, nonce = self._body(body), ts or int(time.time()), nonce or secrets.token_urlsafe(24)
        if agent_secret is not None:
            sig = gw_agent_sign(agent_secret.encode(), method, path, ts, nonce, raw, agent)
        else:
            sig = gw_sign((secret or SECRET_OF[gw]).encode(), gw, method, path, ts, nonce, raw, agent)
        return self.c.request(method, path, content=raw, headers={"x-hq-gw": gw, "x-hq-agent": agent, "x-hq-ts": str(ts),
                                                                   "x-hq-nonce": nonce, "x-hq-sig": sig,
                                                                   "content-type": "application/json"})


    def broker(self, agent: str, path: str, body=None, method: str = "POST", secret: str | None = None, nonce: str | None = None,
               ts: int | None = None, auto_session: bool = True):
        """Signs as the BROKER principal (HQ_BROKER_SECRET, context basht-hq-broker-v1) executing for `agent`; it presents the
        agent's own session key (shared with `agent()`'s auto-binding)."""
        if auto_session:
            body = self._auto_session(agent, path, body)
        raw, ts, nonce = self._body(body), ts or int(time.time()), nonce or secrets.token_urlsafe(24)
        sig = broker_sign((secret or BROKER_SECRET).encode(), method, path, ts, nonce, raw, agent)
        return self.c.request(method, path, content=raw, headers={"x-hq-gw": "BROKER", "x-hq-agent": agent, "x-hq-ts": str(ts),
                                                                   "x-hq-nonce": nonce, "x-hq-sig": sig,
                                                                   "content-type": "application/json"})

    def dispatcher(self, path: str, body=None, method: str = "POST", secret: str | None = None, nonce: str | None = None,
                   ts: int | None = None, agent: str = "dispatcher"):
        """Signs as the DISPATCHER principal (HQ_DISPATCHER_SECRET, context basht-hq-dispatcher-v1; Phase 4 M9)."""
        raw, ts, nonce = self._body(body), ts or int(time.time()), nonce or secrets.token_urlsafe(24)
        sig = dispatcher_sign((secret or DISPATCHER_SECRET).encode(), method, path, ts, nonce, raw, agent)
        return self.c.request(method, path, content=raw, headers={"x-hq-gw": "DISPATCHER", "x-hq-agent": agent,
                                                                   "x-hq-ts": str(ts), "x-hq-nonce": nonce, "x-hq-sig": sig,
                                                                   "content-type": "application/json"})


@pytest.fixture
def hq(hq_env) -> HQClient:
    return HQClient(TestClient(make_app()))


P = "/internal/v1/hq"
# the tenant-data routes whose bodies take `session_key` (store.resolve_scope); the only ones auto_session touches
BOUND_PATHS = frozenset({"/tasks", "/tasks/get", "/tasks/list", "/tasks/transition", "/grants/check", "/approvals/request",
                         "/approvals/consume", "/effects/reserve", "/effects/get", "/effects/in_flight", "/effects/confirm",
                         "/effects/unknown", "/effects/fail", "/effects/retry", "/usage", "/preflight", "/knowledge/propose",
                         "/knowledge/search", "/broker/events",
                         # P2 Track C
                         "/business/fingerprints/check", "/business/fingerprints/reserve", "/business/fingerprints/resolve",
                         # Phase 4
                         "/visual-assets/propose", "/visual-assets/list", "/visual-assets/gate"})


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


def bind(hq: HQClient, task: dict, agent: str | None = None, key: str | None = None, tenant: str | None = None,
         ttl: int | None = None) -> str:
    """Owner/CP binds `key` (default hook:hq:<random>) to the task for its assignee; returns the session key."""
    key = key or ("hook:hq:" + uuid4().hex[:12])
    body = {"agent_id": agent or task["assignee"], "session_key": key, "tenant_id": tenant or task["tenant_id"],
            "task_id": task["task_id"]}
    if ttl:
        body["ttl_seconds"] = ttl
    ok(hq.owner(f"{P}/sessions/bind", body))
    hq.remember(body["agent_id"], body["tenant_id"], task["task_id"], key)
    return key


def session_for(hq: HQClient, agent: str, tenant: str = "alpha") -> str:
    """A live binding of `agent` in `tenant` (a small task assigned to it, bound by the owner/CP), cached per client."""
    cache = hq.__dict__.setdefault("_sessions", {})
    if (agent, tenant) not in cache:
        t = new_task(hq, tenant=tenant, assignee=agent, title=f"session {agent}")
        cache[(agent, tenant)] = bind(hq, t)
    return cache[(agent, tenant)]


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


def broker_principal(agent: str) -> Principal:
    return Principal(kind="broker", gateway="TD-A", agent_id=agent)


DISPATCHER = Principal(kind="dispatcher", agent_id="dispatcher")


__all__ = ["hq_template", "hq_login", "hq_db", "owner_sql", "hq_env", "hq", "HQClient", "HQDatabase", "P", "ok", "code", "seed",
           "new_task", "start", "grant", "bind", "session_for", "as_principal", "OWNER", "agent_principal", "broker_principal", "make_app",
           "DIGEST_A", "DIGEST_B", "SVC_SECRET", "TDA_SECRET", "TDB_SECRET", "BROKER_SECRET", "OWNER_ACCOUNT", "GATEWAY_OF",
           "DISPATCHER_SECRET", "DISPATCHER"]
