"""Shared harness of the B7 file tests: a fake engine with /files (stores what it receives, like ENG-1's bridge would), signed STREAMED
uploads (the declared body hash in x-svc-content-sha256), and the threads harness (tests/basht_threads_support.py) underneath."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from urllib.parse import parse_qs, quote, urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app import basht_files as bf
from app.service_auth import canonical
from tests.basht_threads_support import OWNER, SECRET, URL, Engine

FILES_FEATURES = ["files.v1", "files.office.v1"]
PDF = b"%PDF-1.7\n" + b"0123456789" * 100 + b"\n%%EOF\n"
TEXT = "سطر أول\nsecond line\n".encode()
KIND_BY_EXT = {"pdf": "pdf", "txt": "txt", "md": "md", "csv": "csv", "json": "json", "docx": "docx", "xlsx": "xlsx", "pptx": "pptx",
               "xls": "xls"}


class FileStore:
    """The engine's side of /files: POST stores, GET serves, DELETE removes. `refuse` makes the next POST answer (status, body)."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.blobs: dict[str, bytes] = {}
        self.meta: dict[str, dict] = {}
        self.posts: list[dict] = []
        self.refuse: tuple[int, dict] | None = None
        self.extract: dict | None = None
        self.tamper: dict | None = None
        self.received: list[int] = []
        engine.on("POST", r"/files\?(?P<q>.*)", self.post)
        engine.on("GET", r"/files/(?P<id>[0-9a-f]{32})", self.get)
        engine.on("DELETE", r"/files/(?P<id>[0-9a-f]{32})", self.delete)

    def post(self, c: dict):
        q = {k: v[0] for k, v in parse_qs(c["m"]["q"]).items()}
        got = bytearray()
        try:
            for chunk in c["stream"]:
                got += chunk
        finally:
            self.received.append(len(got))
        c["raw"] = bytes(got)
        self.posts.append(c)
        if int(c["headers"].get("Content-length", "-1")) != len(got):
            return 400, {"ok": False, "error": "corrupt"}  # a short body is never committed
        if self.refuse is not None:
            out, self.refuse = self.refuse, None
            return out
        sha = hashlib.sha256(got).hexdigest()
        fid = hashlib.sha256((q.get("idem", "") + sha).encode()).hexdigest()[:32]
        kind = KIND_BY_EXT.get(q.get("ext") or "", "pdf" if got.startswith(b"%PDF-") else "txt")
        self.blobs[fid] = bytes(got)
        f = {"id": fid, "kind": kind, "mime": bf.KINDS[kind][0], "size": len(got), "sha256": sha, "state": "staged",
             "expiresAt": int(time.time() * 1000) + 86_400_000}
        if self.tamper:
            f.update(self.tamper)
        self.meta[fid] = f
        return 201, {"ok": True, "file": f, "extract": self.extract or {"kind": kind, "truncated": False, "warnings": []}}

    def get(self, c: dict):
        fid = c["m"]["id"]
        if fid not in self.blobs:
            return 404, {"ok": False, "error": "not_found"}
        raw = self.blobs[fid]
        return 200, raw, {"Content-Type": "application/octet-stream", "Content-Length": str(len(raw))}

    def delete(self, c: dict):
        self.blobs.pop(c["m"]["id"], None)
        return 200, {"ok": True, "deleted": True}


@pytest.fixture
def files_env(threads_env, monkeypatch):
    """threads_env + BASHT_FILES=on + an engine that advertises files.v1 (and the extractor)."""
    monkeypatch.setenv("BASHT_FILES", "on")
    threads_env.features = threads_env.features + FILES_FEATURES
    bf.reset_limits()
    store = FileStore(threads_env)
    yield threads_env, store
    bf.reset_limits()


def signed_headers(sha: str, name: str = "a.pdf", *, key: str | None = None, account: UUID | None = OWNER) -> dict[str, str]:
    """The headers of one signed upload (the BFF's side): the canonical string of every signed call, with the DECLARED body hash."""
    target = "/internal/v1/basht/files"
    ts, nonce = int(time.time()), f"f{time.monotonic_ns():023d}"[-24:]
    acct = str(account) if account else None
    sig = hmac.new(SECRET.encode(), canonical("POST", target, ts, nonce, sha, acct), hashlib.sha256).hexdigest()
    h = {"x-svc-ts": str(ts), "x-svc-nonce": nonce, "x-svc-sig": sig, "x-svc-content-sha256": sha,
         "idempotency-key": key or str(uuid4()), "x-file-name": quote(name, safe=""), "content-type": "application/octet-stream"}
    if acct:
        h["x-svc-acct"] = acct
    return h


def upload(client: TestClient, data: bytes, name: str = "تقرير الربع الأول.pdf", *, key: str | None = None, account: UUID | None = OWNER,
           sha: str | None = None, headers: dict | None = None, drop: tuple[str, ...] = ()):
    target = "/internal/v1/basht/files"
    sha = sha or hashlib.sha256(data).hexdigest()
    ts, nonce = int(time.time()), f"f{time.monotonic_ns():023d}"[-24:]
    acct = str(account) if account else None
    sig = hmac.new(SECRET.encode(), canonical("POST", target, ts, nonce, sha, acct), hashlib.sha256).hexdigest()
    h = {"x-svc-ts": str(ts), "x-svc-nonce": nonce, "x-svc-sig": sig, "x-svc-content-sha256": sha,
         "idempotency-key": key or str(uuid4()), "x-file-name": quote(name, safe=""), "content-type": "application/octet-stream"}
    if acct:
        h["x-svc-acct"] = acct
    h.update(headers or {})
    for d in drop:
        h.pop(d, None)
    return client.post(target, content=data, headers=h)


def engine_path_free_of(store: FileStore, *markers: str) -> bool:
    """The engine never saw a name: not in a path, a query or a header."""
    blob = json.dumps([[c["path"], c["headers"]] for c in store.engine.calls if c.get("headers")], ensure_ascii=False)
    return not any(m in blob or quote(m) in blob for m in markers)


def q_of(c: dict) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(c["path"]).query).items()}


__all__ = ["signed_headers", "FILES_FEATURES", "PDF", "TEXT", "FileStore", "files_env", "upload", "engine_path_free_of", "q_of", "URL", "re"]
