"""Shared harness of the B4 thread tests: a FAKE engine bridge (records every call, answers per route) and signed calls that carry an
acting account. Real PostgreSQL comes from tests/conftest.py (pg_owner, pg_runtime_dsn)."""
from __future__ import annotations

import io
import json
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

import app.service_auth as sa
from app import basht_chat as bc
from app import basht_threads as bt
from app.auth import owner as ow
from app.main import app
from app.service_auth import MemoryNonceStore, sign

SECRET = "unit-test-secret-0123456789abcdef-0123456789abcdef"
TOKEN = "app-token-0123456789abcdef0123456789abcd"
URL = "https://engine.example"
CODE = "owner-code-0123456789-ABCDEFGHIJKLmnop"
OWNER = UUID("0aaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
OTHER = UUID("0bbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
BOOT = "a1b2c3d4e5f6"
BOOT2 = "0f0f0f0f0f0f"
ALL_FEATURES = ["voice.speak.v2", "voice.transcribe.v1", "voice.status.v1", "signing.v1", "history.images.v1", "media.inline.v1",
                "media.guard.v1", "runs.runId.v1", "errorCode.rate_limited.v1", "sessions.multi.v1", "send.ws.v1", "events.thread.v1"]
OLD_FEATURES = ALL_FEATURES[:9]


class _Res(io.BytesIO):
    def __init__(self, raw: bytes, status: int = 200, headers: dict | None = None):
        super().__init__(raw)
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Engine:
    """The engine's /app/v1 bridge. `routes` maps (METHOD, regex on the path+query) -> handler(call) returning (status, body) or
    raising (e.g. URLError = no HTTP answer). Every call is recorded with its decoded JSON body."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.lock = threading.Lock()
        self.features = list(ALL_FEATURES)
        self.routes: list[tuple[str, re.Pattern, Callable[[dict], Any]]] = []
        self.on("GET", r"/status", lambda c: (200, {"ok": True, "features": self.features}))
        self.on("POST", r"/threads/(?P<tid>[^/]+)/send", self.accept)
        self.on("GET", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/?]+)\?since=\d+", lambda c: (200, {"ok": True, "thread": c["m"]["tid"], "runId": c["m"]["k"],
                                                                                                   "found": False, "complete": True, "wait": None, "boot": BOOT}))
        self.on("POST", r"/threads/(?P<tid>[^/]+)/sends/(?P<k>[^/]+)/resend", lambda c: self.accept(c, k=c["m"]["k"], resent=True))

    def on(self, method: str, pattern: str, handler: Callable[[dict], Any]) -> None:
        self.routes.insert(0, (method, re.compile(pattern + r"$"), handler))

    @staticmethod
    def accept(c: dict, k: str | None = None, resent: bool = False, boot: str = BOOT, ack: str = "started"):
        k = k or c["body"]["clientMsgId"]
        files = c["body"].get("files") if isinstance(c.get("body"), dict) else None  # B7: the engine echoes the files it put on the turn
        return 202, {"ok": True, "runId": k, "thread": c["m"]["tid"], "ack": ack, "boot": boot, "sessionSha256": "ab" * 32,
                     **({"resent": True} if resent else {}),
                     **({"files": [{"id": f, "n": n, "name": f"doc-{n}.pdf"} for n, f in enumerate(files, 1)]} if files else {})}

    def count(self, method: str, pattern: str) -> int:
        rx = re.compile(pattern + r"$")
        with self.lock:
            return sum(1 for c in self.calls if c["method"] == method and rx.match(c["path"]))

    def thread_calls(self) -> list[dict]:
        with self.lock:
            return [c for c in self.calls if c["path"].startswith("/threads")]

    def __call__(self, req, timeout):
        path = req.full_url.removeprefix(URL + "/app/v1")
        data, stream = req.data, None
        if data is not None and not isinstance(data, (bytes, bytearray)):
            stream, data = data, None  # B7: a streamed body (an iterator of chunks): the route's handler consumes it, like the engine would
        call = {"method": req.get_method(), "path": path, "body": json.loads(data) if data else None, "timeout": timeout,
                "auth": req.get_header("Authorization"), "stream": stream, "headers": dict(req.header_items())}
        with self.lock:
            self.calls.append(call)
        for method, rx, handler in self.routes:
            m = rx.match(path)
            if method == call["method"] and m:
                call["m"] = m.groupdict()
                out = handler(call)
                if isinstance(out, BaseException):
                    raise out
                status, body, *rest = out
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                if status >= 400:
                    raise HTTPError(req.full_url, status, "x", {}, io.BytesIO(raw))
                return _Res(raw, status, *rest)
        raise URLError(f"unexpected engine call {call['method']} {path}")


def no_answer(_c):
    return URLError("connection reset")


@pytest.fixture
def threads_env(monkeypatch, pg_runtime_dsn, pg_owner):
    """Flag on, owner login configured, the runtime DB role, a fake engine. Two accounts: OWNER (the oldest: the approved owner)
    and OTHER (a second, later account)."""
    for k, v in {"APP_ENV": "test", "SERVICE_AUTH_SECRET": SECRET, "SERVICE_NONCE_STORE": "memory", "APP_DATABASE_URL": pg_runtime_dsn,
                 "OWNER_ACCESS_CODE": CODE, "BASHT_CORE_URL": URL, "BASHT_APP_TOKEN": TOKEN, "BASHT_THREADS": "on"}.items():
        monkeypatch.setenv(k, v)
    for var in ("SERVICE_AUTH_SECRET_PREVIOUS", "DATABASE_URL", "BASHT_BRIDGE_SIGNING_SECRET", "BASHT_THREAD_AUTO_TITLES"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sa, "_memory_store", MemoryNonceStore())
    bc.reset_limits()
    bt.reset_caches()
    ow.reset_limits()
    pg_owner.execute("TRUNCATE accounts CASCADE")
    pg_owner.execute("INSERT INTO accounts (id, display_name, created_at) VALUES (%s, 'owner', now() - interval '2 days'), "
                     "(%s, 'other', now() - interval '1 day')", (OWNER, OTHER))
    engine = Engine()
    monkeypatch.setattr(bc, "urlopen", engine)
    yield engine
    bt.reset_caches()


def call(client: TestClient, path: str, body: dict | None = None, account: UUID | None = OWNER, method: str = "POST"):
    raw = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else b"")
    target = "/internal/v1/basht/threads" + path if not path.startswith("/internal") else path
    ts, nonce = int(time.time()), f"n{time.monotonic_ns():023d}"[-24:]
    h = {"x-svc-ts": str(ts), "x-svc-nonce": nonce,
         "x-svc-sig": sign(SECRET.encode(), method, target, ts, nonce, raw, str(account) if account else None)}
    if account:
        h["x-svc-acct"] = str(account)
    if raw:
        h["content-type"] = "application/json"
    return client.request(method, target, content=raw or None, headers=h)


def K(n: int) -> str:
    """A lowercase client message id."""
    return f"{n:08x}-0000-4000-8000-{n:012x}"


def new_thread(client: TestClient, account: UUID = OWNER, **body) -> dict:
    r = call(client, "/create", body, account)
    assert r.status_code == 200, r.text
    return r.json()["thread"]


def send(client: TestClient, tid: str, k: str, message: str = "مرحبا", account: UUID = OWNER, **extra):
    return call(client, "/send", {"tid": tid, "client_msg_id": k, "message": message, **extra}, account)


def age_send(pg_owner, k: str, seconds: int = 120) -> None:
    pg_owner.execute("UPDATE basht_sends SET updated_at = now() - make_interval(secs => %s) WHERE client_msg_id = %s", (seconds, UUID(k)))


def row(pg_owner, k: str) -> dict | None:
    r = pg_owner.execute("SELECT state, run_id, engine_boot, refusal, engine_session_sha256, thread_id, created_at FROM basht_sends "
                         "WHERE client_msg_id = %s", (UUID(k),)).fetchone()
    if r is None:
        return None
    return dict(zip(("state", "run_id", "engine_boot", "refusal", "engine_session_sha256", "thread_id", "created_at"), r))


def at(days: float = 0, seconds: float = 0) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days, seconds=seconds)
