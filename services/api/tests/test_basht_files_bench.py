"""B7: measurement (opt-in: BASHT_FILES_BENCH=1, optional BASHT_FILES_BENCH_OUT=<file.json>). A REAL uvicorn server on loopback, the
fake engine (slow on purpose), real PostgreSQL. Two slow 15,000,000-byte uploads stream at once while 16 clients keep calling a sync
route (the file list: a request-pool thread + PostgreSQL each). Measured: that route's latency with and without the uploads, the
request pool's borrowed tokens during the uploads, how fast a third upload is refused (429 busy), and the process RSS.

Not a CI test (timing): it asserts only the hard properties (busy is fast, the pool is not held, every upload lands)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import statistics
import threading
import time

import httpx
import pytest

from app.main import app
from tests.basht_files_support import files_env, signed_headers  # noqa: F401
from tests.basht_threads_support import OWNER, SECRET, threads_env  # noqa: F401

pytestmark = pytest.mark.skipif(os.environ.get("BASHT_FILES_BENCH") != "1", reason="measurement: BASHT_FILES_BENCH=1")
SIZE = 15_000_000
CHUNK = 64 * 1024


def _rss_mb() -> float:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    return 0.0


def _body(rate_bps: float):
    """15,000,000 deterministic bytes, generated on the fly (never held), at about `rate_bps`."""
    block = b"%PDF-1.7\n" + bytes(range(256)) * 255
    sent = 0
    t0 = time.monotonic()
    while sent < SIZE:
        n = min(CHUNK, SIZE - sent)
        out = (block * (n // len(block) + 1))[:n]
        sent += n
        yield out
        lag = sent / rate_bps - (time.monotonic() - t0)
        if lag > 0:
            time.sleep(lag)


def _sha() -> str:
    h = hashlib.sha256()
    for c in _body(1e12):
        h.update(c)
    return h.hexdigest()


class _LoopTap:
    def __init__(self, inner):
        self.inner, self.loop = inner, None

    async def __call__(self, scope, receive, send):
        self.loop = asyncio.get_running_loop()
        await self.inner(scope, receive, send)


def test_measure_uploads_against_the_request_pool(files_env):
    engine, store = files_env

    def slow_engine(c):  # the engine reads at ~6 MB/s and only hashes (holds nothing)
        h, n = hashlib.sha256(), 0
        for chunk in c["stream"]:
            h.update(chunk)
            n += len(chunk)
            time.sleep(len(chunk) / 6e6)
        fid = hashlib.sha256((c["path"] + h.hexdigest()).encode()).hexdigest()[:32]
        return 201, {"ok": True, "file": {"id": fid, "kind": "pdf", "mime": "application/pdf", "size": n, "sha256": h.hexdigest(),
                                          "state": "staged", "expiresAt": int(time.time() * 1000) + 86_400_000},
                     "extract": {"kind": "pdf", "truncated": False, "warnings": []}}
    engine.on("POST", r"/files\?.*", slow_engine)

    import uvicorn
    tap = _LoopTap(app)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(tap, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(0.02)
    base = f"http://127.0.0.1:{port}"
    sha = _sha()

    from tests.basht_threads_support import call as signed_call  # noqa: F401
    from app.service_auth import sign

    def list_call(cli: httpx.Client) -> float:
        target, raw = "/internal/v1/basht/files/list", b"{}"
        ts, nonce = int(time.time()), f"b{time.monotonic_ns():023d}"[-24:]
        h = {"x-svc-ts": str(ts), "x-svc-nonce": nonce, "x-svc-acct": str(OWNER), "content-type": "application/json",
             "x-svc-sig": sign(SECRET.encode(), "POST", target, ts, nonce, raw, str(OWNER))}
        t0 = time.monotonic()
        r = cli.post(base + target, content=raw, headers=h)
        assert r.status_code == 200, r.text
        return (time.monotonic() - t0) * 1000

    def hammer(seconds: float, out: list[float]) -> None:
        with httpx.Client(timeout=30) as cli:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                out.append(list_call(cli))

    def pct(xs: list[float], p: float) -> float:
        xs = sorted(xs)
        return round(xs[min(len(xs) - 1, int(p * len(xs)))], 1) if xs else 0.0

    # 1) baseline: 16 clients, 4 s, no upload
    base_lat: list[float] = []
    hs = [threading.Thread(target=hammer, args=(4.0, base_lat)) for _ in range(16)]
    [h.start() for h in hs]
    [h.join() for h in hs]

    # 2) two slow uploads (client ~2.5 MB/s, engine ~6 MB/s) + the same 16 clients + a third upload attempt + samples
    results: list = []
    rss0 = _rss_mb()

    def do_upload() -> None:
        with httpx.Client(timeout=200) as cli:
            hdr = signed_headers(sha, "bench.pdf") | {"content-length": str(SIZE)}
            t0 = time.monotonic()
            r = cli.post(base + "/internal/v1/basht/files", content=_body(2.5e6), headers=hdr)
            results.append((r.status_code, round(time.monotonic() - t0, 2)))

    ups = [threading.Thread(target=do_upload) for _ in range(2)]
    [u.start() for u in ups]
    time.sleep(1.0)
    busy_ms = []
    for _ in range(3):
        # a raw socket: the request head and the first 64 KiB, then the answer (an HTTP client library would first finish sending
        # the whole body; the API answers without reading it)
        hdr = signed_headers(sha, "third.pdf") | {"content-length": str(SIZE), "host": "127.0.0.1"}
        head = "POST /internal/v1/basht/files HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdr.items()) + "\r\n"
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sk:
            t0 = time.monotonic()
            sk.sendall(head.encode() + next(_body(1e12)))
            got = sk.recv(4096)
            busy_ms.append(round((time.monotonic() - t0) * 1000, 1))
        assert got.startswith(b"HTTP/1.1 429") and b'"busy"' in got, got[:200]
    up_lat: list[float] = []
    borrowed: list[int] = []
    rss: list[float] = []
    hs = [threading.Thread(target=hammer, args=(4.0, up_lat)) for _ in range(16)]
    [h.start() for h in hs]
    stop = time.monotonic() + 4.0
    while time.monotonic() < stop:
        async def tok():
            import anyio.to_thread
            return anyio.to_thread.current_default_thread_limiter().borrowed_tokens
        borrowed.append(asyncio.run_coroutine_threadsafe(tok(), tap.loop).result(5))
        rss.append(_rss_mb())
        time.sleep(0.05)
    [h.join() for h in hs]
    [u.join() for u in ups]
    upload_threads_alive = sum(1 for t in threading.enumerate() if t.name == "basht-file-upload")
    server.should_exit = True
    th.join(10)

    report = {
        "uploads": results, "third_upload_busy_ms": busy_ms,
        "list_ms_without_uploads": {"n": len(base_lat), "p50": pct(base_lat, .5), "p95": pct(base_lat, .95), "max": pct(base_lat, 1)},
        "list_ms_during_uploads": {"n": len(up_lat), "p50": pct(up_lat, .5), "p95": pct(up_lat, .95), "max": pct(up_lat, 1)},
        "pool_borrowed_tokens_during_uploads": {"max": max(borrowed), "mean": round(statistics.mean(borrowed), 2), "limit": 40},
        "rss_mb": {"before": round(rss0, 1), "max_during": round(max(rss), 1)},
        "upload_threads_left": upload_threads_alive,
    }
    out = os.environ.get("BASHT_FILES_BENCH_OUT")
    if out:
        with open(out, "w") as f:
            json.dump(report, f, indent=2)
    print(json.dumps(report, indent=2))
    assert [s for s, _ in results] == [201, 201]
    assert max(busy_ms) < 1000
    assert upload_threads_alive == 0
