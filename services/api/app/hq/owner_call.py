"""W3/W4 + pilot: the owner's command-line client for the HQ control plane (docs/hq/OWNER_OPS.md).

    python -m app.hq.owner_call get /agents                        owner-signed GET (allow-list: owner_ops.GET_ROUTES)
    python -m app.hq.owner_call post /kill-switch '{"scope":"agent:ibdaa","active":true}'   allow-listed owner POST (owner_ops)
    python -m app.hq.owner_call import-knowledge <file-or-dir>...  POST each batch to /knowledge/import (a directory: its
                                                                   manifest.json order, else batch_*.json in name order)
    python -m app.hq.owner_call pilot-bootstrap [--dry-run] <plan.json>
    python -m app.hq.owner_call kill-switch-drill <agent> [--tenant T] [--no-dispatch]
    python -m app.hq.owner_call read-artifact <tenant> <task_id> <filename> [version]   read-only, text printed in numbered chunks
    python -m app.hq.owner_call whoami-owner                       read-only: the single public.accounts id (MIGRATION_DATABASE_URL)
    python -m app.hq.owner_call                                    (no arguments) the arguments come from OWNER_OPS_ARGS (Railway job)

It signs exactly as the web BFF signs an owner call (app/service_auth.py, context safwan-svc-v1, with the owner account in
x-svc-acct), so the control plane sees the OWNER principal. Environment (nothing is ever taken from the command line):
  HQ_CP_URL            the control plane base URL INCLUDING /internal/v1/hq, e.g.
                       http://safwan-api.railway.internal:<PORT>/internal/v1/hq (inside the project) or
                       https://<public HQ domain>/internal/v1/hq (HQ_PUBLIC_INGRESS=hq-only on the API)
  SERVICE_AUTH_SECRET  the BFF/owner key (the same value the API holds)
  HQ_OWNER_ACCOUNT_ID  the owner's account UUID (public.accounts), sent as x-svc-acct

No secret, header or record body is printed: only status codes, counts and the control plane's JSON for read routes. The import is
idempotent (same seed_key + version + content = `unchanged`), all-or-nothing PER BATCH, and stops at the first refused batch so a
re-run resumes cleanly; every file is checked (size, manifest sha256, the route's model) before the first one is sent.
Exit codes: 0 ok, 2 not configured / bad arguments, 3 refused or unreachable.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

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


def _manifest_entries(directory: Path) -> list[dict]:
    """manifest.json {"files": [{"file", "sha256", ...}]} as written by the pilot knowledge build; [] when absent or another shape."""
    try:
        man = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    files = man.get("files") if isinstance(man, dict) else None
    return [f for f in files if isinstance(f, dict) and isinstance(f.get("file"), str)] if isinstance(files, list) else []


def knowledge_files(paths: list[Path]) -> list[Path]:
    """A directory with a manifest -> its files in manifest order; a directory without one -> batch_*.json in name order; a file ->
    itself. (The pilot set: hq-knowledge/pilot/first_*.json first, the whole directory later; re-sending a file is `unchanged`.)"""
    out: list[Path] = []
    for p in paths:
        if p.is_dir():
            listed = _manifest_entries(p)
            out += [p / f["file"] for f in listed] if listed else sorted(p.glob("batch_*.json"))
        else:
            out.append(p)
    return list(dict.fromkeys(out))


def _check_batch(f: Path) -> dict:
    """Everything is checked before the FIRST send, so a bad file never leaves a half-imported set."""
    if not f.is_file():
        raise ValueError("missing")
    raw = f.read_bytes()
    if len(raw) > MAX_BATCH_BYTES:
        raise ValueError("batch_too_large")
    want = next((e.get("sha256") for e in _manifest_entries(f.parent) if e["file"] == f.name), None)
    if want is not None and hashlib.sha256(raw).hexdigest() != want:
        raise ValueError("sha256_differs_from_manifest")
    batch = json.loads(raw)
    if not isinstance(batch, dict) or set(batch) != {"label", "records"}:
        raise ValueError("batch must be {label, records}")
    try:
        from .router import KnowledgeImportIn
    except ImportError:          # pragma: no cover - only outside the API's environment
        KnowledgeImportIn = None
    if KnowledgeImportIn is not None:
        try:
            KnowledgeImportIn.model_validate(batch)
        except ValidationError as e:
            raise ValueError("refused by the route's model: " + ", ".join(sorted({x["type"] for x in e.errors()}))[:200]) from None
    return batch


def check_knowledge(paths: list[Path], out=print) -> int:
    """The same checks as import_knowledge, sending nothing (pilot-bootstrap --dry-run)."""
    for f in knowledge_files(paths):
        try:
            n = len(_check_batch(f)["records"])
        except ValueError as e:
            out(json.dumps({"ok": False, "batch": f.name, "error": str(e)}))
            return 2
        out(json.dumps({"ok": True, "batch": f.name, "records": n, "checked": True}))
    return 0


def import_knowledge(client: OwnerClient, paths: Path | list[Path], out=print) -> int:
    files = knowledge_files(paths if isinstance(paths, list) else [paths])
    if not files:
        out(json.dumps({"ok": False, "error": "no batch files"}))
        return 2
    batches = []
    for f in files:
        try:
            batches.append((f, _check_batch(f)))
        except ValueError as e:
            out(json.dumps({"ok": False, "batch": f.name, "error": str(e)}))
            return 2
    totals = {"batches": 0, "records": 0, "inserted": 0, "unchanged": 0, "retired": 0}
    for f, batch in batches:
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


USAGE = ("usage: get <route> | post <route> <json-file-or-inline> | import-knowledge <file-or-dir>... | "
         "read-artifact <tenant> <task_id> <filename> [version] | pilot-bootstrap [--dry-run] <plan.json> | kill-switch-drill <agent> [--tenant T] [--no-dispatch] | whoami-owner "
         "(or no arguments and OWNER_OPS_ARGS)")


def main(argv: list[str] | None = None, send: Sender = _urllib_send, out=print) -> int:
    from . import owner_ops

    args = list(sys.argv[1:] if argv is None else argv)
    if not args and os.environ.get("OWNER_OPS_ARGS"):     # the temporary Railway job: one variable picks the step
        args = shlex.split(os.environ["OWNER_OPS_ARGS"])
    try:
        if args == ["whoami-owner"]:                       # database only: needs none of the HQ variables
            return owner_ops.whoami_owner(dict(os.environ), out)
        if len(args) == 3 and args[:2] == ["pilot-bootstrap", "--dry-run"]:   # sends nothing: needs no key
            return owner_ops.pilot_bootstrap(None, owner_ops.load_plan(args[2]), out, dry_run=True,
                                             check_files=lambda files: check_knowledge(files, out))
    except owner_ops.OpsError as e:
        out(json.dumps({"ok": False, "error": str(e), **e.extra}))
        return e.exit_code
    except OSError:
        out(json.dumps({"ok": False, "error": "file not readable"}))
        return 2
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
            return owner_ops.get(client, args[1], out, secret)
        if len(args) == 3 and args[0] == "post":
            return owner_ops.post(client, args[1], args[2], out, secret)
        if len(args) in (4, 5) and args[0] == "read-artifact":     # read-only: <tenant> <task_id> <filename> [version]
            return owner_ops.read_artifact(client, args[1], args[2], args[3], args[4] if len(args) == 5 else None, out, secret)
        if len(args) >= 2 and args[0] == "import-knowledge":
            return import_knowledge(client, [Path(a) for a in args[1:]], out)
        if len(args) == 2 and args[0] == "pilot-bootstrap":
            return owner_ops.pilot_bootstrap(client, owner_ops.load_plan(args[1]), out, secret=secret,
                                             import_files=lambda files: import_knowledge(client, files, out))
        if len(args) >= 2 and args[0] == "kill-switch-drill":
            rest, tenant, dispatch = args[2:], "basht-internal", True
            if "--no-dispatch" in rest:
                rest.remove("--no-dispatch")
                dispatch = False
            if len(rest) == 2 and rest[0] == "--tenant":
                tenant, rest = rest[1], []
            if not rest:
                return owner_ops.kill_switch_drill(client, args[1], out, tenant=tenant, dispatch=dispatch)
    except owner_ops.OpsError as e:
        out(json.dumps({"ok": False, "error": str(e), **e.extra}))
        return e.exit_code
    except ValueError as e:
        out(json.dumps({"ok": False, "error": str(e)}))
        return 2
    except (urllib.error.URLError, TimeoutError, OSError):
        out(json.dumps({"ok": False, "error": "unreachable_or_unreadable"}))
        return 3
    out(json.dumps({"ok": False, "error": USAGE}))
    return 2


if __name__ == "__main__":
    sys.exit(main())
