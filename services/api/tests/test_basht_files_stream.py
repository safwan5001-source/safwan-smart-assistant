"""B7: the STREAMED upload, driven through the ASGI app with a real multi-chunk body (Starlette's TestClient delivers a body as ONE
message, so it cannot show chunking). Real PostgreSQL, the fake engine of tests/basht_files_support.py, the real engine thread.

What is proved here:
  - the body reaches the engine chunk by chunk, and the LAST chunk only after the count and the signed hash matched;
  - a body that differs from what was signed, ends early, runs long, or whose client goes away never reaches the engine whole and
    leaves no row; the upload slot is always given back;
  - while a body streams, NO thread of the request pool (anyio's default limiter, 40 tokens) is borrowed."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time

import anyio.to_thread

from app import basht_files as bf
from app.main import app
from tests.basht_files_support import files_env, signed_headers  # noqa: F401
from tests.basht_threads_support import threads_env  # noqa: F401

CHUNK = 64 * 1024


def body_of(n: int) -> bytes:
    return b"%PDF-1.7\n" + bytes((i * 7) % 251 for i in range(n - 9))


def run_upload(chunks: list[bytes], headers: dict[str, str], *, delay: float = 0.0, disconnect_after: int | None = None,
               content_length: int | None = None, sample: list | None = None) -> tuple[int, dict]:
    """One upload through the ASGI app: `chunks` as separate http.request messages (`delay` seconds apart). `sample` collects the
    request pool's borrowed tokens each time the app asks for the next chunk."""
    total = sum(len(c) for c in chunks) if content_length is None else content_length
    hdrs = [(k.encode(), v.encode()) for k, v in headers.items()] + [(b"content-length", str(total).encode())]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/internal/v1/basht/files", "raw_path": b"/internal/v1/basht/files", "query_string": b"", "root_path": "",
             "headers": hdrs, "client": ("127.0.0.1", 1), "server": ("testserver", 80)}
    out: dict = {"status": None, "body": b""}

    async def main() -> None:
        it = iter(enumerate(chunks))
        done = asyncio.Event()

        async def receive():
            if sample is not None:
                sample.append(anyio.to_thread.current_default_thread_limiter().borrowed_tokens)
            nxt = next(it, None)
            if nxt is None:
                await done.wait()
                return {"type": "http.disconnect"}
            i, c = nxt
            if disconnect_after is not None and i >= disconnect_after:
                return {"type": "http.disconnect"}
            if delay:
                await asyncio.sleep(delay)
            return {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}

        async def send(m):
            if m["type"] == "http.response.start":
                out["status"] = m["status"]
            elif m["type"] == "http.response.body":
                out["body"] += m.get("body", b"")
                if not m.get("more_body"):
                    done.set()

        await app(scope, receive, send)

    asyncio.run(main())
    return out["status"], (json.loads(out["body"]) if out["body"] else {})


def chunked(data: bytes, size: int = CHUNK) -> list[bytes]:
    return [data[i:i + size] for i in range(0, len(data), size)]


def wait_slots() -> None:
    deadline = time.monotonic() + 5
    while bf._slots._value != bf.UPLOAD_SLOTS and time.monotonic() < deadline:  # noqa: SLF001
        time.sleep(0.01)
    assert bf._slots._value == bf.UPLOAD_SLOTS  # noqa: SLF001


def test_a_multi_chunk_body_is_forwarded_whole_without_borrowing_a_pool_thread(files_env, pg_owner):
    engine, store = files_env
    data = body_of(3 * 1024 * 1024 + 123)
    sample: list[int] = []
    status, j = run_upload(chunked(data), signed_headers(hashlib.sha256(data).hexdigest(), "كبير.pdf"), sample=sample)
    assert status == 201, j
    assert store.posts[0]["raw"] == data and j["size"] == len(data)
    # sampled each time the app asked for the next chunk (the pre-checks ran before the first one): nothing borrowed while streaming
    assert len(sample) >= len(chunked(data)) and max(sample) == 0, sample
    wait_slots()


def test_the_last_chunk_is_held_back_until_the_signed_hash_matches(files_env, pg_owner):
    engine, store = files_env
    data = body_of(1024 * 1024)
    parts = chunked(data)
    status, j = run_upload(parts, signed_headers(hashlib.sha256(data + b"!").hexdigest()))
    assert status == 400 and j["detail"]["reason"] == "digest_mismatch"
    wait_slots()
    # at most everything but the held-back last chunk (chunks still queued are dropped too): the engine never had it whole
    assert len(store.received) == 1 and store.received[0] <= len(data) - len(parts[-1])
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0
    wait_slots()


def test_a_body_longer_or_shorter_than_its_content_length_is_refused(files_env, pg_owner):
    engine, store = files_env
    data = body_of(300_000)
    sha = hashlib.sha256(data).hexdigest()
    status, j = run_upload(chunked(data), signed_headers(sha), content_length=len(data) - 1)
    assert status == 400 and j["detail"]["reason"] == "length_mismatch"
    status, j = run_upload(chunked(data), signed_headers(sha), content_length=len(data) + 1)
    assert status == 400 and j["detail"]["reason"] == "length_mismatch"
    assert all(n < len(data) + 1 for n in store.received)
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0
    wait_slots()


def test_a_client_that_goes_away_mid_body_leaves_nothing(files_env, pg_owner):
    engine, store = files_env
    data = body_of(600_000)
    status, j = run_upload(chunked(data), signed_headers(hashlib.sha256(data).hexdigest()), disconnect_after=4)
    assert status == 400 and j["detail"]["reason"] == "incomplete"
    wait_slots()
    assert len(store.received) == 1 and store.received[0] < len(data)
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0
    wait_slots()


def test_a_body_that_takes_too_long_is_cut_at_the_deadline(files_env, pg_owner, monkeypatch):
    engine, store = files_env
    monkeypatch.setattr(bf, "UPLOAD_DEADLINE", 0.6)
    data = body_of(10 * CHUNK)
    t0 = time.monotonic()
    status, j = run_upload(chunked(data), signed_headers(hashlib.sha256(data).hexdigest()), delay=0.2)
    assert status == 408 and j["detail"]["code"] == "request_timeout"
    assert time.monotonic() - t0 < 3
    wait_slots()  # the engine thread has ended (and recorded what it received) before its slot is free: no race with the fake engine
    assert len(store.received) == 1 and store.received[0] < len(data)
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0
    wait_slots()


def test_the_first_bytes_are_checked_even_when_they_arrive_in_tiny_pieces(files_env):
    engine, store = files_env
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 9000
    status, j = run_upload(chunked(png, 3), signed_headers(hashlib.sha256(png).hexdigest(), "x.png"))
    assert status == 415 and j["detail"]["reason"] == "image" and store.posts == []
    text = ("سطر " * 3000).encode()
    status, j = run_upload(chunked(text, 7), signed_headers(hashlib.sha256(text).hexdigest(), "t.txt"))  # cuts inside characters
    assert status == 201 and store.posts[0]["raw"] == text
    wait_slots()
