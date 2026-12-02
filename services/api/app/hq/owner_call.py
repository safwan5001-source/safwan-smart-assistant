"""W3/W4: the owner's command-line client for the HQ control plane (read-only smoke checks and the knowledge seed import).

    python -m app.hq.owner_call get /agents                        owner-signed GET, prints the JSON answer
    python -m app.hq.owner_call get /audit/verify
    python -m app.hq.owner_call import-knowledge <dir>             POST every <dir>/batch_*.json to /knowledge/import, in name order

It signs exactly as the web BFF signs an owner call (app/service_auth.py, context safwan-svc-v1, with the owner account in
x-svc-acct), so the control plane sees the OWNER principal. Environment (nothing is ever taken from the command line):
  HQ_CP_URL            the control plane base URL INCLUDING /internal/v1/hq, e.g.
                       http://safwan-api.railway.internal:<PORT>/internal/v1/hq (inside the project) or
                       https://<public HQ domain>/internal/v1/hq (HQ_PUBLIC_INGRESS=hq-only on the API)
  SERVICE_AUTH_SECRET  the BFF/owner key (the same value the API holds)
  HQ_OWNER_ACCOUNT_ID  the owner's account UUID (public.accounts), sent as x-svc-acct

No secret, header or record body is printed: only status codes, counts and the control plane's JSON for read routes. The import is
idempotent (same seed_key + version + content = `unchanged`), all-or-nothing PER BATCH, and stops at the first refused batch so a
re-run resumes cleanly. Exit codes: 0 ok, 2 not configured / bad arguments, 3 refused or unreachable.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from ..service_auth import MIN_SECRET_BYTES, sign
from .auth import looks_unrendered

Sender = Callable[[str, str, dict, bytes], tuple[int, bytes]]
MAX_BATCH_BYTES = 1_000_000     # the API's generic /internal/ body ceiling is 1 MiB (app/main.py)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # a redirect would re-send a signed owner call elsewhere: refuse
        return None


_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def _urllib_send(method: str, url: str, headers: dict, body: bytes) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body if method != "GET" else None, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=60) as r:                      # noqa: S310 - owner-configured control-plane URL
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def signed_headers(secret: bytes, account: str, method: str, target: str, body: bytes) -> dict:
    ts, nonce = int(time.time()), secrets.token_urlsafe(24)
    return {"x-svc-ts": str(ts), "x-svc-nonce": nonce, "x-svc-acct": account,
            "x-svc-sig": sign(secret, method, target, ts, nonce, body, account), "content-type": "application/json"}


class OwnerClient:
    def __init__(self, base_url: str, secret: bytes, account: str, send: Sender = _urllib_send) -> None:
        u = urllib.parse.urlsplit(base_url.rstrip("/"))
        if u.scheme not in ("http", "https") or not u.netloc or u.query or u.fragment or u.username or u.password:
            raise ValueError("HQ_CP_URL must be an http(s) URL without credentials, query or fragment")
        if u.scheme == "http" and not (u.hostname or "").endswith(".railway.internal") and u.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("HQ_CP_URL must be https (http only for *.railway.internal or loopback)")
        if not u.path.endswith("/internal/v1/hq"):
            raise ValueError("HQ_CP_URL must end with /internal/v1/hq")
        self.base, self.path, self.secret, self.account, self.send = base_url.rstrip("/"), u.path, secret, account, send

    def call(self, method: str, route: str, payload: dict | None = None) -> tuple[int, dict]:
        if not route.startswith("/") or "?" in route or ".." in route:
            raise ValueError("route must be a path under the control plane, e.g. /agents")
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        target = self.path + route
        status, raw = self.send(method, self.base + route, signed_headers(self.secret, self.account, method, target, body), body)
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {"error": "non_json_reply"}
        return status, data if isinstance(data, dict) else {"result": data}


def import_knowledge(client: OwnerClient, directory: Path, out=print) -> int:
    files = sorted(directory.glob("batch_*.json"))
    if not files:
        out(json.dumps({"ok": False, "error": "no batch_*.json files"}))
        return 2
    totals = {"batches": 0, "records": 0, "inserted": 0, "unchanged": 0, "retired": 0}
    for f in files:
        raw = f.read_bytes()
        if len(raw) > MAX_BATCH_BYTES:
            out(json.dumps({"ok": False, "batch": f.name, "error": "batch_too_large"}))
            return 2
        batch = json.loads(raw)
        if not isinstance(batch, dict) or set(batch) != {"label", "records"}:
            out(json.dumps({"ok": False, "batch": f.name, "error": "batch must be {label, records}"}))
            return 2
        status, data = client.call("POST", "/knowledge/import", batch)
        if status != 200:
            detail = data.get("detail") if isinstance(data.get("detail"), dict) else {}
            # code and finding positions only (never a matched value: the control plane does not echo one either)
            out(json.dumps({"ok": False, "batch": f.name, "status": status, "code": detail.get("code"),
                            "findings": (detail.get("findings") or [])[:20]}))
            return 3
        totals["batches"] += 1
        for k in ("records", "inserted", "unchanged", "retired"):
            totals[k] += int(data.get(k, 0))
        out(json.dumps({"ok": True, "batch": f.name, **{k: data.get(k) for k in ("records", "inserted", "unchanged", "retired")}}))
    out(json.dumps({"ok": True, "total": totals}))
    return 0


def main(argv: list[str] | None = None, send: Sender = _urllib_send, out=print) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    base, secret, account = os.environ.get("HQ_CP_URL", ""), os.environ.get("SERVICE_AUTH_SECRET", ""), os.environ.get("HQ_OWNER_ACCOUNT_ID", "")
    try:
        acct = str(UUID(account))
        if acct != account.lower() or UUID(account).int == 0:
            raise ValueError
    except ValueError:
        out(json.dumps({"ok": False, "error": "HQ_OWNER_ACCOUNT_ID must be the owner's account UUID"}))
        return 2
    if not base or len(secret.encode()) < MIN_SECRET_BYTES or looks_unrendered(secret) or looks_unrendered(base):
        out(json.dumps({"ok": False, "error": "not_configured (HQ_CP_URL, SERVICE_AUTH_SECRET)"}))
        return 2
    try:
        client = OwnerClient(base, secret.encode(), acct, send)
        if len(args) == 2 and args[0] == "get":
            status, data = client.call("GET", args[1])
            out(json.dumps({"status": status, "body": data}, ensure_ascii=False))
            return 0 if status == 200 else 3
        if len(args) == 2 and args[0] == "import-knowledge":
            return import_knowledge(client, Path(args[1]), out)
    except ValueError as e:
        out(json.dumps({"ok": False, "error": str(e)}))
        return 2
    except (urllib.error.URLError, TimeoutError, OSError):
        out(json.dumps({"ok": False, "error": "unreachable"}))
        return 3
    out(json.dumps({"ok": False, "error": "usage: get <route> | import-knowledge <dir>"}))
    return 2


if __name__ == "__main__":
    sys.exit(main())
