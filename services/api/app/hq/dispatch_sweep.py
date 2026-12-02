"""Phase 4 (M9): the wake-up sweep as its own process, signed with the DISPATCHER key — never with the owner's BFF secret.

  python -m app.hq.dispatch_sweep            one sweep (a Railway cron service runs it every minute once approved)
  python -m app.hq.dispatch_sweep --limit 50

Environment: HQ_CP_URL (the control plane's base URL, e.g. http://safwan-api.railway.internal:<PORT>/internal/v1/hq; on Railway: http://${{safwan-api.RAILWAY_PRIVATE_DOMAIN}}:${{safwan-api.PORT}}/internal/v1/hq) and
HQ_DISPATCHER_SECRET (>= 32 bytes, distinct from every other key). The process holds no other secret: it cannot sign as the owner,
a gateway or the broker, and the control plane accepts its key on exactly one route (POST /tasks/dispatch). Exit codes: 0 swept,
2 not configured, 3 refused / unreachable (the next run retries; dispatch is idempotent per task).
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from .auth import DISPATCHER, DISPATCHER_AGENT, DISPATCHER_SECRET, MIN_SECRET_BYTES, dispatcher_sign, looks_unrendered


def sweep(base_url: str, secret: bytes, limit: int = 20, timeout: float = 15.0) -> dict:
    url = base_url.rstrip("/") + "/tasks/dispatch"
    target = urllib.parse.urlsplit(url).path
    body = json.dumps({"limit": limit}).encode()
    ts, nonce = int(time.time()), secrets.token_urlsafe(24)
    headers = {"x-hq-gw": DISPATCHER, "x-hq-agent": DISPATCHER_AGENT, "x-hq-ts": str(ts), "x-hq-nonce": nonce,
               "x-hq-sig": dispatcher_sign(secret, "POST", target, ts, nonce, body), "content-type": "application/json"}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # internal network only
    with opener.open(urllib.request.Request(url, data=body, method="POST", headers=headers), timeout=timeout) as r:  # noqa: S310
        return json.loads(r.read())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=20)
    a = ap.parse_args(argv)
    base, secret = os.environ.get("HQ_CP_URL", ""), os.environ.get(DISPATCHER_SECRET, "")
    if not base or len(secret.encode()) < MIN_SECRET_BYTES or looks_unrendered(secret) or looks_unrendered(base):
        print(json.dumps({"ok": False, "error": "not_configured"}))
        return 2
    try:
        out = sweep(base, secret.encode(), limit=max(1, min(a.limit, 100)))
    except urllib.error.HTTPError as e:
        print(json.dumps({"ok": False, "error": f"http_{e.code}"}))
        return 3
    except (urllib.error.URLError, TimeoutError, OSError):
        print(json.dumps({"ok": False, "error": "unreachable"}))
        return 3
    # counts and statuses only: no briefs, titles or tenant data in the cron log
    print(json.dumps({"ok": True, "processed": out.get("processed", 0),
                      "by_status": {s: sum(1 for x in out.get("results", []) if x.get("status") == s)
                                    for s in {x.get("status") for x in out.get("results", [])}}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
