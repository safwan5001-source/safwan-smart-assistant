"""B7 review (2, MEDIUM): the request -> engine-thread hand-over (_Pipe) must never lose, duplicate or reorder a chunk, whatever the
timing: a chunk that arrives exactly as the thread's poll times out used to be dropped (the pending queue.get() was cancelled after it
had already taken the item). No database, no engine: the pipe alone, under randomized gaps around a very short poll."""
from __future__ import annotations

import asyncio
import random
import threading
import time

from app import basht_files as bf


def _run(monkeypatch, n_items: int, gaps: list[float], poll: float = 0.002) -> list[bytes]:
    monkeypatch.setattr(bf, "PIPE_POLL", poll)
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    try:
        async def mk():
            return asyncio.Queue(maxsize=bf.QUEUE_CHUNKS), loop.create_future()
        q, done = asyncio.run_coroutine_threadsafe(mk(), loop).result()
        pipe = bf._Pipe(loop, q, threading.Event(), done, time.monotonic() + 60)  # noqa: SLF001
        got: list[bytes] = []
        c = threading.Thread(target=lambda: got.extend(pipe.chunks()))
        c.start()
        for i in range(n_items):
            time.sleep(gaps[i % len(gaps)])
            asyncio.run_coroutine_threadsafe(q.put(b"%06d" % i), loop).result()
        asyncio.run_coroutine_threadsafe(q.put(bf._END), loop).result()  # noqa: SLF001
        c.join(10)
        assert not c.is_alive()
        return got
    finally:
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(5)  # let a cancelled get finish before the loop stops
        loop.call_soon_threadsafe(loop.stop)
        th.join(5)
        loop.close()


def test_no_chunk_is_lost_when_it_arrives_at_the_poll_timeout(monkeypatch):
    rnd = random.Random(7)
    for trial in range(6):
        gaps = [rnd.choice((0.0, 0.0005, 0.0015, 0.002, 0.0021, 0.0025, 0.004)) for _ in range(50)]
        got = _run(monkeypatch, 300, gaps)
        assert got == [b"%06d" % i for i in range(300)], f"trial {trial}: {300 - len(got)} chunk(s) lost or reordered"


def test_an_abort_stops_a_waiting_thread_within_one_poll(monkeypatch):
    monkeypatch.setattr(bf, "PIPE_POLL", 0.05)
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    try:
        async def mk():
            return asyncio.Queue(maxsize=4), loop.create_future()
        q, done = asyncio.run_coroutine_threadsafe(mk(), loop).result()
        pipe = bf._Pipe(loop, q, threading.Event(), done, time.monotonic() + 60)  # noqa: SLF001
        out: dict = {}

        def consume():
            try:
                list(pipe.chunks())
            except bf._Abort:  # noqa: SLF001
                out["aborted"] = time.monotonic()
        c = threading.Thread(target=consume)
        c.start()
        time.sleep(0.2)  # a slow client: nothing arrives
        t0 = time.monotonic()
        pipe.aborted.set()
        c.join(2)
        assert "aborted" in out and out["aborted"] - t0 < 0.5  # never the 130 s socket timeout
    finally:
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop).result(5)  # let a cancelled get finish before the loop stops
        loop.call_soon_threadsafe(loop.stop)
        th.join(5)
        loop.close()
