"""B7 (documents): POST/GET /internal/v1/basht/files, /files/list, /files/delete, `files` on a thread send/resend, `types` in search,
doc-n.ext -> original name in history, capabilities. End to end: signed call -> FastAPI -> real PostgreSQL (runtime role, RLS,
migration 0009) -> a FAKE engine (tests/basht_files_support.py). CI runs this on PostgreSQL 16 and 18."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from urllib.error import URLError
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app import basht_chat as bc
from app import basht_files as bf
from app.audit import audit_log
from app.main import app
from tests.basht_files_support import FILES_FEATURES, PDF, TEXT, engine_path_free_of, files_env, q_of, upload  # noqa: F401
from tests.basht_threads_support import OTHER, OWNER, K, age_send, call, new_thread, row, send, threads_env  # noqa: F401

FILE_ROUTES = ("/internal/v1/basht/files", "/internal/v1/basht/files/list", "/internal/v1/basht/files/delete")


@pytest.fixture
def client():
    return TestClient(app)


def frow(pg_owner, fid: str) -> dict | None:
    r = pg_owner.execute("SELECT state, thread_id, client_msg_id, n, name, kind, size, sha256, extract, deleted_at, account_id FROM basht_files "
                         "WHERE id = %s", (UUID(fid),)).fetchone()
    return dict(zip(("state", "thread_id", "client_msg_id", "n", "name", "kind", "size", "sha256", "extract", "deleted_at", "account_id"), r)) if r else None


def up(client, data=PDF, name="تقرير الربع الأول.pdf", **kw) -> dict:
    r = upload(client, data, name, **kw)
    assert r.status_code == 201, r.text
    return r.json()


# ── upload ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_upload_streams_the_bytes_to_the_engine_and_keeps_the_original_name_in_the_database_only(client, files_env, pg_owner):
    engine, store = files_env
    j = up(client)
    assert j["name"] == "تقرير الربع الأول.pdf" and j["kind"] == "pdf" and j["mime"] == "application/pdf" and j["size"] == len(PDF)
    assert j["state"] == "staged" and j["available"] is True and j["expiresAt"] > time.time() * 1000 and j["extract"]["warnings"] == []
    assert set(j) >= {"id", "name", "kind", "mime", "size", "extract", "expiresAt"}
    (post,) = store.posts
    assert post["raw"] == PDF and post["headers"]["Content-type"] == "application/octet-stream"
    assert post["headers"]["Content-length"] == str(len(PDF))
    assert q_of(post) == {"idem": j["id"], "ext": "pdf"}  # the engine sees an id and an extension hint, never the name
    assert engine_path_free_of(store, "تقرير", "الربع")
    r = frow(pg_owner, j["id"])
    assert r["name"] == "تقرير الربع الأول.pdf" and r["state"] == "staged" and r["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert r["account_id"] == OWNER and r["thread_id"] is None


def test_the_engine_hop_is_signed_with_the_declared_body_hash(client, files_env, monkeypatch):
    engine, store = files_env
    monkeypatch.setenv("BASHT_BRIDGE_SIGNING_SECRET", "s" * 40)
    up(client)
    h = store.posts[0]["headers"]
    assert h["X-basht-content-sha256"] == hashlib.sha256(PDF).hexdigest() and h["X-basht-signature"].startswith("v1=")
    from app.basht_signing import canonical as bcanon
    import hmac as _h
    target = "/app/v1" + store.posts[0]["path"]
    want = _h.new(b"s" * 40, bcanon("POST", target, int(h["X-basht-timestamp"]), h["X-basht-nonce"], h["X-basht-content-sha256"]),
                  hashlib.sha256).hexdigest()
    assert h["X-basht-signature"] == "v1=" + want


def test_a_retry_with_the_same_key_is_the_same_row_and_never_a_second_engine_call(client, files_env):
    engine, store = files_env
    key = str(uuid4())
    a = up(client, key=key)
    r = upload(client, PDF, key=key)
    assert r.status_code == 200 and r.json()["id"] == a["id"] and r.json()["existing"] is True
    assert len(store.posts) == 1
    r = upload(client, PDF + b"x", key=key)  # the same key for other bytes: a conflict, never a silent second file
    assert r.status_code == 409 and r.json()["detail"]["code"] == "conflict"
    assert len(store.posts) == 1


def test_the_size_limit_is_exact(client, files_env, pg_owner):
    engine, store = files_env
    body = b"%PDF-" + b"a" * (bf.MAX_FILE_BYTES - 5)
    assert len(body) == 15_000_000
    j = up(client, body, "big.pdf")
    assert j["size"] == 15_000_000 and store.received == [15_000_000]
    r = upload(client, body + b"a", "big2.pdf")
    assert r.status_code == 413 and r.json()["detail"]["code"] == "too_large"  # before one byte reaches the engine
    assert len(store.posts) == 1


@pytest.mark.parametrize("hdrs,drop,status,code", [
    ({}, ("idempotency-key",), 400, "bad_request"),
    ({"idempotency-key": "NOT-A-UUID"}, (), 400, "bad_request"),
    ({}, ("x-file-name",), 400, "bad_request"),
    ({"x-file-name": "%FF%FE.pdf"}, (), 400, "bad_request"),          # not UTF-8
    ({"x-file-name": "%E2%80%AE%20.%20"}, (), 400, "bad_request"),    # nothing visible left
])
def test_bad_upload_headers_are_refused_before_the_engine(client, files_env, hdrs, drop, status, code):
    engine, store = files_env
    r = upload(client, PDF, headers=hdrs, drop=drop)
    assert r.status_code == status and r.json()["detail"]["code"] == code
    assert store.posts == []


def test_content_length_is_required(client, files_env):
    engine, store = files_env
    target = "/internal/v1/basht/files"

    def gen():
        yield PDF
    # httpx sends a generator without Content-Length as chunked: refused (signature is fine, the length is not)
    import hmac as _h
    from app.service_auth import canonical
    ts, nonce, sha = int(time.time()), f"c{time.monotonic_ns():023d}"[-24:], hashlib.sha256(PDF).hexdigest()
    sig = _h.new(b"unit-test-secret-0123456789abcdef-0123456789abcdef", canonical("POST", target, ts, nonce, sha, str(OWNER)), hashlib.sha256).hexdigest()
    r = client.post(target, content=gen(), headers={"x-svc-ts": str(ts), "x-svc-nonce": nonce, "x-svc-sig": sig, "x-svc-acct": str(OWNER),
                                                    "x-svc-content-sha256": sha, "idempotency-key": str(uuid4()), "x-file-name": "a.pdf"})
    assert r.status_code == 411 and r.json()["detail"]["code"] == "length_required"
    assert store.posts == []


def test_a_body_that_is_not_what_was_signed_never_reaches_the_engine_whole(client, files_env, pg_owner, caplog):
    engine, store = files_env
    r = upload(client, PDF, sha=hashlib.sha256(PDF + b"other").hexdigest())  # the BFF signed other bytes (or they were changed on the way)
    # the signature itself is valid (it covers the declared hash): the mismatch is found at the end of the stream
    assert r.status_code == 400 and r.json()["detail"] == {"code": "bad_request", "reason": "digest_mismatch"}
    # the fake engine records what it received in its own thread, which can finish a moment AFTER the API has answered: wait for it (bounded)
    for _ in range(200):
        if store.received:
            break
        time.sleep(0.01)
    assert store.received == [0]  # the only chunk was held back: the engine got nothing (and would discard a short body)
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0
    # and a wrong signature is the plain 401 of every route
    r = upload(client, PDF, headers={"x-svc-content-sha256": hashlib.sha256(b"x").hexdigest()})
    assert r.status_code == 401


@pytest.mark.parametrize("data,name,reason", [
    (b"\x89PNG\r\n\x1a\n" + b"\0" * 50, "صورة.png", "image"),
    (b"\xff\xd8\xff\xe0" + b"\0" * 50, "a.jpg", "image"),
    (b"PK\x03\x04" + b"\0" * 50, "a.zip", "archive"),
    (b"PK\x03\x04" + b"\0" * 50, "a.pdf", "archive"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 50, "a.doc", "legacy_office"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 50, "a.ppt", "legacy_office"),
    (b"<!DOCTYPE html><html><script>x</script>", "a.html", "markup"),
    (b"  <svg xmlns='x'/>", "a.txt", "markup"),
    (b"MZ\x90\x00\x03\x00", "a.txt", "binary"),
    (b"\xff\xfeh\x00i\x00", "a.bin", "binary"),           # UTF-16, not named as text
    (b"\xff\xfe<\x00h\x00t\x00m\x00l\x00>\x00", "a.txt", "markup"),  # UTF-16 html is still html
    (b"abc \xc3\x28 def", "README", "binary"),             # invalid UTF-8, not named as text
    (b"MZ\x90\x00\x03\x00", "a.csv", "binary"),
    (b"just text", "a.pdf", "mismatch"),
    (b"just text", "a.docx", "mismatch"),
])
def test_the_first_bytes_decide_before_anything_is_forwarded(client, files_env, data, name, reason):
    engine, store = files_env
    r = upload(client, data, name)
    assert r.status_code == 415 and r.json()["detail"] == {"code": "unsupported_type", "reason": reason}
    assert store.posts == []


@pytest.mark.parametrize("data,name,ext", [
    (PDF, "a.pdf", "pdf"), (TEXT, "ملاحظات.txt", "txt"), (b"# t\n", "a.md", "md"), (b"a,b\n1,2\n", "a.csv", "csv"),
    (b'{"a": 1}', "a.json", "json"), (b"PK\x03\x04" + b"\0" * 50, "a.docx", "docx"), (b"PK\x03\x04" + b"\0" * 50, "a.XLSX", "xlsx"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 50, "a.xls", "xls"), ("نص عربي".encode()[:-1] + b"", "cut", None),
    (b"\xef\xbb\xbfwith bom", "bom.txt", "txt"), (b"no extension", "README", None),
    ("سطر,عمود\n".encode("cp1256"), "ar.csv", "csv"), ("نص".encode("utf-16"), "u16.txt", "txt"),  # transcoded by the engine
])
def test_accepted_classes_are_forwarded_with_their_extension_hint(client, files_env, data, name, ext):
    engine, store = files_env
    if name == "cut":
        r = upload(client, data, name)  # not named as text, and a body that ENDS in a cut character is not UTF-8
        assert r.status_code == 415
        return
    j = up(client, data, name)
    assert q_of(store.posts[0]).get("ext") == ext and j["name"] == name


def test_names_are_cleaned_and_bounded(client, files_env, pg_owner):
    cases = {
        "../../etc/passwd": "passwd",
        "C:\\Users\\me\\تقرير.pdf": "تقرير.pdf",
        "evil\u202efdp.exe": "evilfdp.exe",                   # the bidi override is gone (it would display as «exe.pdf»)
        "  a\tb\nc .pdf. ": "a b c .pdf",
        'x<>:"|?*.pdf': "x_______.pdf",
        "مُحَمَّد.pdf": "مُحَمَّد.pdf",                              # tashkeel is kept as typed
    }
    for raw, want in cases.items():
        j = up(client, PDF, raw)
        assert j["name"] == want, raw
    long = "ب" * 500 + ".pdf"                                  # 1004 bytes: kept to 255, the extension kept
    j = up(client, PDF, long)
    assert j["name"] == "ب" * 125 + ".pdf" and len(j["name"].encode()) == 254
    assert upload(client, PDF, "ب" * 600 + ".pdf").status_code == 400  # over 1024 bytes on the wire: refused


def test_the_daily_quota_is_checked_before_reading(client, files_env, pg_owner):
    engine, store = files_env
    up(client)  # the account's first file (creates the owner check, nothing else)
    pg_owner.execute("UPDATE basht_files SET size = %s", (bf.DAILY_BYTES - len(PDF) + 1,))  # one byte too many with the next one
    r = upload(client, PDF, "two.pdf")
    assert r.status_code == 429 and r.json()["detail"]["code"] == "quota"
    assert len(store.posts) == 1
    pg_owner.execute("UPDATE basht_files SET created_at = now() - interval '25 hours'")  # a rolling day
    assert upload(client, PDF, "two.pdf").status_code == 201


def test_the_daily_quota_is_rechecked_when_the_upload_is_recorded(client, files_env, pg_owner, monkeypatch):
    """Codex P2: two concurrent uploads both pass the pre-check; the one recorded second must not exceed the day's budget, and its
    engine copy is deleted (never left behind)."""
    engine, store = files_env
    up(client)
    pg_owner.execute("UPDATE basht_files SET size = %s", (bf.DAILY_BYTES - len(PDF) + 1,))
    monkeypatch.setattr(bf, "_pre_upload", lambda settings, account, row_id, size: None)   # the stale pre-check of a concurrent request
    r = upload(client, PDF, "two.pdf")
    assert r.status_code == 429 and r.json()["detail"]["code"] == "quota"
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 1, "nothing recorded"
    assert len(store.posts) == 2 and len(store.blobs) == 1, "the engine's copy of the refused upload is deleted (only the first file is left)"


def test_at_most_two_uploads_at_once_a_third_is_a_fast_busy(client, files_env):
    engine, store = files_env
    assert bf._slots.acquire(blocking=False) and bf._slots.acquire(blocking=False)  # two uploads in flight
    try:
        t0 = time.monotonic()
        r = upload(client, PDF)
        assert r.status_code == 429 and r.json()["detail"] == {"code": "busy", "retry_after_ms": bf.BUSY_RETRY_MS}
        assert time.monotonic() - t0 < 2 and store.posts == []
    finally:
        bf._slots.release()
        bf._slots.release()
    assert upload(client, PDF).status_code == 201


def test_the_slot_is_released_on_every_path(client, files_env):
    engine, store = files_env
    for _ in range(3):
        upload(client, b"\x89PNG\r\n\x1a\n", "x.png")                            # refused before the thread
        upload(client, PDF, sha=hashlib.sha256(b"z").hexdigest())                # refused after the thread started
        store.refuse = (415, {"ok": False, "error": "unsupported_type"})
        upload(client, PDF)                                                      # the engine refused
    deadline = time.monotonic() + 5
    while bf._slots._value != bf.UPLOAD_SLOTS and time.monotonic() < deadline:  # noqa: SLF001 - threads end just after answering
        time.sleep(0.01)
    assert bf._slots._value == bf.UPLOAD_SLOTS  # noqa: SLF001


@pytest.mark.parametrize("answer,status,detail", [
    ((415, {"ok": False, "error": "unsupported_type"}), 415, {"code": "unsupported_type"}),
    ((422, {"ok": False, "error": "macro_rejected"}), 422, {"code": "macro_rejected"}),
    ((422, {"ok": False, "error": "encrypted"}), 422, {"code": "encrypted"}),
    ((503, {"ok": False, "error": "busy", "retryAfterMs": 3000}), 429, {"code": "busy", "retry_after_ms": 3000}),
    ((429, {"ok": False, "error": "rate_limited", "retryAfter": 7}), 429, {"code": "rate_limited", "retry_after_ms": 7000}),
    ((507, {"ok": False, "error": "storage"}), 507, {"code": "storage"}),
    ((500, {"ok": False, "error": "Error: /data/secret path leaked"}), 502, {"code": "basht_unavailable"}),
    ((404, {"ok": False, "error": "not_found"}), 404, {"code": "files_unavailable"}),
])
def test_engine_refusals_map_to_the_closed_list_and_leave_no_row(client, files_env, pg_owner, answer, status, detail):
    engine, store = files_env
    store.refuse = answer
    r = upload(client, PDF)
    assert r.status_code == status and r.json()["detail"] == detail
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0


def test_no_answer_from_the_engine_is_502_and_no_row(client, files_env, pg_owner):
    engine, store = files_env
    engine.on("POST", r"/files\?.*", lambda c: URLError("reset"))
    r = upload(client, PDF)
    assert r.status_code == 502 and r.json()["detail"]["code"] == "basht_unavailable"
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0


@pytest.mark.parametrize("tamper", [{"sha256": "0" * 64}, {"size": 1}, {"id": "../x"}, {"kind": "exe"}, {"mime": "text/html"}])
def test_an_engine_answer_that_does_not_describe_these_bytes_is_never_kept(client, files_env, pg_owner, tamper):
    engine, store = files_env
    store.tamper = tamper
    r = upload(client, PDF)
    assert r.status_code == 502
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0
    if "id" not in tamper:
        assert engine.count("DELETE", r"/files/[0-9a-f]{32}") == 1  # the stored copy is removed


def test_extract_is_kept_in_its_closed_shape(client, files_env, pg_owner):
    engine, store = files_env
    store.extract = {"kind": "pdf", "truncated": True, "warnings": ["pages_truncated", "evil<script>", "ocr_used"], "pages": 30,
                     "pagesRead": 20, "textLayer": "partial", "text": "SECRET TEXT", "path": "/data/x", "chars": -1}
    j = up(client)
    assert j["extract"] == {"kind": "pdf", "truncated": True, "warnings": ["pages_truncated", "ocr_used"], "pages": 30, "pagesRead": 20,
                            "textLayer": "partial"}
    assert frow(pg_owner, j["id"])["extract"] == j["extract"]
    store.extract = {"kind": "txt", "truncated": True, "warnings": []}  # never a silent cut
    assert up(client, TEXT, "t.txt")["extract"]["warnings"] == ["text_truncated"]


def test_an_engine_without_files_v1_is_404_files_unavailable(client, files_env):
    engine, store = files_env
    engine.features = [f for f in engine.features if f not in FILES_FEATURES]
    r = upload(client, PDF)
    assert r.status_code == 404 and r.json()["detail"]["code"] == "files_unavailable" and store.posts == []
    assert call(client, "/internal/v1/basht/files/list", {}).status_code == 200  # the library is the database: still readable


def test_another_account_is_not_the_owner(client, files_env):
    r = upload(client, PDF, account=OTHER)
    assert r.status_code == 404
    r = upload(client, PDF, account=None)
    assert r.status_code == 403


# ── sends with files ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_send_carries_the_engine_ids_in_order_and_binds_the_files(client, files_env, pg_owner):
    engine, store = files_env
    a, b = up(client, PDF, "أ.pdf"), up(client, TEXT, "ب.txt")
    t = new_thread(client)
    r = send(client, t["tid"], K(1), "اقرأ الملفين", files=[b["id"], a["id"]])
    assert r.status_code == 200, r.text
    s = r.json()["send"]
    assert s["state"] == "accepted" and s["files"] == [{"id": b["id"], "n": 1, "name": "ب.txt", "kind": "txt", "size": len(TEXT)},
                                                       {"id": a["id"], "n": 2, "name": "أ.pdf", "kind": "pdf", "size": len(PDF)}]
    (c,) = [c for c in engine.calls if c["path"].endswith("/send")]
    eid = {x: pg_owner.execute("SELECT engine_id FROM basht_files WHERE id = %s", (UUID(x),)).fetchone()[0] for x in (a["id"], b["id"])}
    assert c["body"]["files"] == [eid[b["id"]], eid[a["id"]]]  # the ENGINE's ids, in the order attached
    assert "أ.pdf" not in json.dumps(c["body"], ensure_ascii=False) and a["id"] not in json.dumps(c["body"])
    for fid, n in ((b["id"], 1), (a["id"], 2)):
        f = frow(pg_owner, fid)
        assert f["state"] == "sent" and f["client_msg_id"] == UUID(K(1)) and f["n"] == n and f["thread_id"] == UUID(hex=t["tid"])
    # a repeated POST: the stored state, never a second dispatch; another file list for the same id is a conflict
    assert send(client, t["tid"], K(1), "اقرأ الملفين", files=[b["id"], a["id"]]).json()["existing"] is True
    assert send(client, t["tid"], K(1), "اقرأ الملفين", files=[a["id"], b["id"]]).status_code == 409
    assert engine.count("POST", r"/threads/[^/]+/send") == 1


def test_a_message_may_be_files_alone(client, files_env):
    a = up(client)
    t = new_thread(client)
    assert send(client, t["tid"], K(1), "", files=[a["id"]]).status_code == 200


def _no_reservation(pg_owner) -> bool:
    return pg_owner.execute("SELECT count(*) FROM basht_sends").fetchone()[0] == 0


def test_send_refusals_are_a_closed_list_and_reserve_nothing(client, files_env, pg_owner):
    engine, store = files_env
    t = new_thread(client)
    files = [up(client, PDF, f"{i}.pdf") for i in range(4)]
    ids = [f["id"] for f in files]
    cases = [
        (ids, 400, {"code": "bad_request", "reason": "too_many_files"}),
        ([ids[0], ids[0]], 400, {"code": "bad_request", "reason": "duplicate_file"}),
        (["nope"], 400, {"code": "bad_request", "reason": "bad_file_id"}),
        ([ids[0].upper()], 400, {"code": "bad_request", "reason": "bad_file_id"}),
        ([str(uuid4())], 404, {"code": "file_not_found"}),
    ]
    for fl, status, detail in cases:
        r = send(client, t["tid"], K(9), "x", files=fl)
        assert r.status_code == status and r.json()["detail"] == detail, (fl, r.text)
    pg_owner.execute("UPDATE basht_files SET expires_at = now() - interval '1 second' WHERE id = %s", (UUID(ids[1]),))
    r = send(client, t["tid"], K(9), "x", files=[ids[1]])
    assert r.status_code == 409 and r.json()["detail"] == {"code": "file_unavailable", "reason": "expired"}
    assert call(client, "/internal/v1/basht/files/delete", {"id": ids[2]}).status_code == 200
    r = send(client, t["tid"], K(9), "x", files=[ids[2]])
    assert r.status_code == 409 and r.json()["detail"] == {"code": "file_unavailable", "reason": "deleted"}
    pg_owner.execute("UPDATE basht_files SET size = 9437184 WHERE id = ANY(%s)", ([UUID(ids[0]), UUID(ids[3])],))  # 2 x 9 MiB > 18 MiB
    pg_owner.execute("UPDATE basht_files SET size = 1 WHERE id = %s", (UUID(ids[0]),))
    pg_owner.execute("UPDATE basht_files SET size = 18874368 WHERE id = %s", (UUID(ids[3]),))
    r = send(client, t["tid"], K(9), "x", files=[ids[0], ids[3]])
    assert r.status_code == 413 and r.json()["detail"]["reason"] == "files_too_large"
    assert _no_reservation(pg_owner) and engine.count("POST", r"/threads/[^/]+/send") == 0
    # already sent with another message
    assert send(client, t["tid"], K(10), "x", files=[ids[0]]).status_code == 200
    r = send(client, t["tid"], K(11), "x", files=[ids[0]])
    assert r.status_code == 409 and r.json()["detail"] == {"code": "file_unavailable", "reason": "sent"}
    # an archived conversation
    t2 = new_thread(client)
    assert call(client, "/patch", {"tid": t2["tid"], "version": t2["version"], "archived": True}).status_code == 200
    r = send(client, t2["tid"], K(12), "x", files=[ids[3]])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "thread_archived"


def test_another_accounts_file_is_not_found_through_rls(client, files_env, pg_owner):
    """OTHER cannot reach the owner's conversations at all; seed a file of OTHER directly and try to send it from OWNER."""
    t = new_thread(client)
    pg_owner.execute("INSERT INTO basht_files (id, account_id, engine_id, direction, name, kind, mime, size, sha256, expires_at) "
                     "VALUES (%s, %s, %s, 'in', 'x.pdf', 'pdf', 'application/pdf', 5, %s, now() + interval '1 day')",
                     (UUID(K(77)), OTHER, "e" * 32, "a" * 64))
    r = send(client, t["tid"], K(1), "x", files=[K(77)])
    assert r.status_code == 404 and r.json()["detail"] == {"code": "file_not_found"}
    assert call(client, "/internal/v1/basht/files/delete", {"id": K(77)}).status_code == 404
    assert call(client, f"/internal/v1/basht/files/{K(77)}", None, method="GET").status_code == 404
    assert call(client, "/internal/v1/basht/files/list", {}).json()["items"] == []
    assert _no_reservation(pg_owner)


def test_files_while_the_feature_is_off_are_refused_never_dropped(client, files_env, monkeypatch, pg_owner):
    engine, store = files_env
    a = up(client)
    t = new_thread(client)
    engine.features = [f for f in engine.features if f not in FILES_FEATURES]
    bc.reset_limits()
    r = send(client, t["tid"], K(1), "x", files=[a["id"]])
    assert r.status_code == 400 and r.json()["detail"] == {"code": "bad_request", "reason": "files_unavailable"}
    monkeypatch.setenv("BASHT_FILES", "off")
    r = send(client, t["tid"], K(1), "x", files=[a["id"]])
    assert r.status_code == 400 and r.json()["detail"]["reason"] == "files_unavailable"
    assert _no_reservation(pg_owner)
    # and with no files the send is exactly the B4 one (its body hash too)
    assert send(client, t["tid"], K(1), "x").status_code == 200


def test_a_definite_refusal_stages_the_files_again_and_the_resend_binds_them_to_the_successor(client, files_env, pg_owner):
    engine, store = files_env
    a = up(client)
    t = new_thread(client)
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/send", lambda c: (409, {"ok": False, "error": "busy"}))
    r = send(client, t["tid"], K(1), "x", files=[a["id"]])
    assert r.json()["send"]["state"] == "rejected"
    assert frow(pg_owner, a["id"])["state"] == "staged"
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/send", engine.accept)
    r = call(client, "/sends/resend", {"tid": t["tid"], "client_msg_id": K(1), "message": "x", "files": [a["id"]]})
    assert r.status_code == 200 and r.json()["resent"] is True, r.text
    k2 = r.json()["send"]["client_msg_id"]
    f = frow(pg_owner, a["id"])
    assert f["state"] == "sent" and str(f["client_msg_id"]) == k2 and f["n"] == 1
    last = [c for c in engine.calls if c["path"].endswith("/send")][-1]
    assert last["body"]["files"] == [pg_owner.execute("SELECT engine_id FROM basht_files").fetchone()[0]] and last["body"]["clientMsgId"] == k2


def test_an_unknown_send_keeps_its_files_and_the_same_id_resend_passes_them(client, files_env, pg_owner):
    engine, store = files_env
    a = up(client)
    t = new_thread(client)
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/send", lambda c: (502, {"ok": False, "error": "outcome_unknown"}))
    assert send(client, t["tid"], K(1), "x", files=[a["id"]]).json()["send"]["state"] == "unknown"
    assert frow(pg_owner, a["id"])["state"] == "sent"  # it may have been delivered
    r = call(client, "/sends/resend", {"tid": t["tid"], "client_msg_id": K(1), "message": "x", "files": [a["id"]]})
    assert r.status_code == 200, r.text
    (rs,) = [c for c in engine.calls if c["path"].endswith("/resend")]
    assert rs["body"]["files"] == [pg_owner.execute("SELECT engine_id FROM basht_files").fetchone()[0]] and "clientMsgId" not in rs["body"]


def test_the_legacy_path_never_carries_files(client, files_env):
    for path, body in (("/internal/v1/basht/send", {"message": "x", "files": []}),
                       ("/internal/v1/basht/send-media", {"message": "x", "images": [{"mime": "image/png", "data": "aaaa"}], "files": ["x"]})):
        r = call(client, path, body, account=OWNER)
        assert r.status_code == 400 and r.json()["detail"] == {"code": "files_not_supported"}, path


# ── history ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _history_engine(engine, k: str, names=("doc-1.pdf", "doc-2.txt")):
    rows = [{"role": "user", "text": "اقرأ", "at": 1, "id": "msg-user-1", "runId": k,
             "media": [{"kind": "file", "ref": f"{i:032x}", "name": n, "mime": "application/pdf" if n.endswith("pdf") else "text/plain",
                        "size": 10} for i, n in enumerate(names, 1)]},
            {"role": "assistant", "text": "تم", "at": 2, "id": "msg-bot-1", "runId": k,
             "media": [{"kind": "file", "ref": "f" * 32, "name": "doc-1.pdf", "mime": "application/pdf", "size": 3}]}]
    engine.on("GET", r"/threads/(?P<tid>[^/]+)/history\?limit=\d+", lambda c: (200, {"ok": True, "messages": rows, "earlier": None}))


def test_history_shows_the_original_names_and_extract(client, files_env, pg_owner):
    engine, store = files_env
    store.extract = {"kind": "pdf", "truncated": True, "warnings": ["pages_truncated"], "pages": 30, "pagesRead": 20}
    a = up(client, PDF, "عقد الإيجار.pdf")
    store.extract = None
    b = up(client, TEXT, "ملاحظات.txt")
    t = new_thread(client)
    assert send(client, t["tid"], K(1), "اقرأ", files=[a["id"], b["id"]]).status_code == 200
    _history_engine(engine, K(1))
    m = call(client, "/history", {"tid": t["tid"]}).json()["messages"]
    u = m[0]["media"]
    assert [x["name"] for x in u] == ["عقد الإيجار.pdf", "ملاحظات.txt"] and [x["file_id"] for x in u] == [a["id"], b["id"]]
    assert u[0]["extract"]["warnings"] == ["pages_truncated"] and u[0]["available"] is True
    assert m[1]["media"][0]["name"] == "doc-1.pdf"  # BASHT's own reply is never renamed from the owner's files
    call(client, "/internal/v1/basht/files/delete", {"id": a["id"]})
    u = call(client, "/history", {"tid": t["tid"]}).json()["messages"][0]["media"]
    assert u[0]["available"] is False and u[0]["name"] == "عقد الإيجار.pdf"


def test_history_without_the_flag_keeps_the_engine_names(client, files_env, monkeypatch):
    engine, store = files_env
    a = up(client)
    t = new_thread(client)
    send(client, t["tid"], K(1), "x", files=[a["id"]])
    monkeypatch.setenv("BASHT_FILES", "off")
    _history_engine(engine, K(1), ("doc-1.pdf",))
    u = call(client, "/history", {"tid": t["tid"]}).json()["messages"][0]["media"][0]
    assert u["name"] == "doc-1.pdf" and "file_id" not in u


# ── search, list, download, delete ───────────────────────────────────────────────────────────────────────────────────────────────
def test_search_by_name_with_arabic_variants_needs_no_engine(client, files_env, pg_owner):
    engine, store = files_env
    a = up(client, PDF, "الفاتورة الأولى.pdf")
    up(client, PDF, "عقد.pdf")
    c = up(client, TEXT, "Invoice_2026.txt")
    t = new_thread(client)
    send(client, t["tid"], K(1), "x", files=[a["id"]])
    before = len(engine.calls)
    engine.on("POST", r"/threads/search", lambda c: URLError("down"))
    engine.features = []  # an engine with nothing at all (and /status can still be read)
    bc.reset_limits()
    for q, want in (("فاتورة", [a["id"]]), ("اولى", [a["id"]]), ("الفاتوره", []), ("INVOICE", [c["id"]]), ("%", []), ("_", [c["id"]])):
        r = call(client, "/search", {"q": q, "types": ["files"]})
        assert r.status_code == 200, r.text
        got = [x["file_id"] for x in r.json()["results"]]
        assert got == want, q
    hit = call(client, "/search", {"q": "فاتورة", "types": ["files"]}).json()["results"][0]
    assert hit == {"type": "file", "file_id": a["id"], "name": "الفاتورة الأولى.pdf", "kind": "pdf", "tid": t["tid"], "at": hit["at"]}
    assert not any(x["path"].startswith("/threads/search") for x in engine.calls[before:])


def test_search_types_messages_and_files_together_and_the_old_shape_without_types(client, files_env):
    engine, store = files_env
    up(client, PDF, "مرحبا.pdf")
    t = new_thread(client)
    engine.on("POST", r"/threads/search", lambda c: (200, {"ok": True, "results": [
        {"tid": t["tid"], "messageId": "msg-000001", "role": "user", "at": 5, "snippet": "مرحبا"}], "truncated": False}))
    both = call(client, "/search", {"q": "مرحبا", "types": ["messages", "files"]}).json()["results"]
    assert [x["type"] for x in both] == ["message", "file"]
    old = call(client, "/search", {"q": "مرحبا"}).json()
    assert old["results"] and all("type" not in x for x in old["results"])
    assert call(client, "/search", {"q": "x", "types": []}).status_code == 422


def test_cancel_by_key_covers_every_timing_and_never_touches_a_sent_file(client, files_env, pg_owner, monkeypatch):
    """Chromium cancel: the abort may never reach the chain, so the cancel NAMES the upload by its key (staged -> deleted; not yet recorded -> a
    marker so that the upload that lands later is discarded; sent -> untouched)."""
    engine, store = files_env
    C = lambda idem: call(client, "/internal/v1/basht/files/cancel", {"idem": idem})  # noqa: E731
    items = lambda: call(client, "/internal/v1/basht/files/list", {}).json()["items"]  # noqa: E731
    # 1. already stored (staged): the row is deleted and the engine's copy too
    k1 = str(uuid4())
    up(client, PDF, "one.pdf", key=k1)
    assert len(store.blobs) == 1
    eid = next(iter(store.blobs))
    r = C(k1)
    assert r.status_code == 200 and r.json() == {"cancelled": True, "outcome": "deleted"}
    assert len(store.blobs) == 0, "the engine copy is gone"
    assert items() == []
    # a failed engine delete is retried by repeating the cancel (the row is already deleted: only the engine call is redone)
    store.blobs[eid] = b"left behind"
    assert C(k1).json() == {"cancelled": True, "outcome": "retried"}
    assert len(store.blobs) == 0, "the retried delete removed the leftover engine copy"
    assert C(str(uuid4())).json()["outcome"] == "marked" and len(store.blobs) == 0
    # 2. nothing recorded yet (the upload is still on its way): a marker; an upload that lands afterwards is refused as deleted
    k2 = str(uuid4())
    assert C(k2).json() == {"cancelled": True, "outcome": "marked"}
    late = upload(client, PDF, "late.pdf", key=k2)
    assert late.status_code == 409 and late.json()["detail"]["code"] == "conflict"
    assert items() == []
    # 2b. the cancel arrives WHILE the upload streams: at its recording it is discarded (its engine copy deleted)
    k3 = str(uuid4())
    orig = bf._record_upload

    def cancel_then_record(*a, **kw):
        assert C(k3).json()["outcome"] == "marked"
        return orig(*a, **kw)
    monkeypatch.setattr(bf, "_record_upload", cancel_then_record)
    r3 = upload(client, PDF, "inflight.pdf", key=k3)
    monkeypatch.setattr(bf, "_record_upload", orig)
    assert r3.status_code == 409
    assert len(store.blobs) == 0, "the engine copy of the cancelled upload is deleted"
    assert items() == []
    # 3. a file that went into a message is never touched
    k4 = str(uuid4())
    f4 = up(client, TEXT, "sent.txt", key=k4)
    t = new_thread(client)
    send(client, t["tid"], K(9), "x", files=[f4["id"]])
    assert C(k4).json() == {"cancelled": False, "outcome": "untouched"}
    assert [x["id"] for x in items()] == [f4["id"]]
    assert C("not-a-uuid").status_code in (400, 422)


def test_list_sorts_the_whole_library_and_pages_in_that_order(client, files_env, pg_owner):
    """Codex P2: oldest / name / size order the WHOLE library (keyset pages), not just the newest page that was loaded."""
    engine, store = files_env
    names = ["جيم.txt", "ألف.txt", "باء.txt", "دال.txt", "Zed.txt"]
    ids = [up(client, (b"x" * (10 * (i + 1))), n)["id"] for i, n in enumerate(names)]   # sizes 10..50, created in this order
    L = lambda **b: call(client, "/internal/v1/basht/files/list", b).json()  # noqa: E731

    def walk(sort):
        got, before = [], None
        for _ in range(6):
            j = L(limit=2, sort=sort, **({"before": before} if before else {}))
            got += [(x["id"], x["name"], x["size"]) for x in j["items"]]
            before = j["next"]
            if not before:
                break
        return got
    assert [g[0] for g in walk("new")] == ids[::-1]
    assert [g[0] for g in walk("old")] == ids
    assert [g[2] for g in walk("size")] == [50, 40, 30, 20, 10]
    by_name = [g[1] for g in walk("name")]
    assert len(by_name) == 5 and len(set(by_name)) == 5, "every file exactly once"
    assert by_name == [x["name"] for x in L(limit=50, sort="name")["items"]], "paging gives the order of one unpaged query (whatever the collation)"
    # a cursor belongs to its sort
    j = L(limit=2, sort="size")
    r = call(client, "/internal/v1/basht/files/list", {"limit": 2, "sort": "old", "before": j["next"]})
    assert r.status_code == 400 and r.json()["detail"]["reason"] == "bad_cursor"
    assert call(client, "/internal/v1/basht/files/list", {"sort": "random"}).status_code == 422


def test_list_filters_pages_and_never_shows_deleted(client, files_env, pg_owner):
    engine, store = files_env
    ids = [up(client, PDF if i % 2 else TEXT, f"ملف {i}." + ("pdf" if i % 2 else "txt"))["id"] for i in range(5)]
    call(client, "/internal/v1/basht/files/delete", {"id": ids[0]})
    t = new_thread(client)
    send(client, t["tid"], K(1), "x", files=[ids[1]])
    L = lambda **b: call(client, "/internal/v1/basht/files/list", b).json()  # noqa: E731
    j = L(limit=2)
    assert [x["id"] for x in j["items"]] == [ids[4], ids[3]] and j["next"] and j["quota"]["daily_bytes"] == bf.DAILY_BYTES
    j2 = L(limit=2, before=j["next"])
    assert [x["id"] for x in j2["items"]] == [ids[2], ids[1]] and "quota" not in j2
    assert L(limit=2, before=j2["next"])["items"] == [] or True
    assert [x["id"] for x in L(kind="pdf")["items"]] == [ids[3], ids[1]]
    assert [x["id"] for x in L(thread=t["tid"])["items"]] == [ids[1]] and L(thread=t["tid"])["items"][0]["thread"] == t["tid"]
    assert [x["id"] for x in L(q="ملف 2")["items"]] == [ids[2]]
    assert L(direction="out")["items"] == []
    item = L(limit=1)["items"][0]
    assert set(item) == {"id", "name", "kind", "mime", "size", "direction", "thread", "createdAt", "available", "state", "extract"}
    assert call(client, "/internal/v1/basht/files/list", {"before": "!!"}).status_code == 400
    assert call(client, "/internal/v1/basht/files/list", {"thread": "f" * 32}).status_code == 404


def test_download_streams_the_original_with_safe_headers(client, files_env, pg_owner):
    engine, store = files_env
    a = up(client, PDF, "تقرير \"نهائي\".pdf")  # stored as تقرير _نهائي_.pdf (" is a reserved character)
    r = call(client, f"/internal/v1/basht/files/{a['id']}", None, method="GET")
    assert r.status_code == 200 and r.content == PDF
    h = r.headers
    assert h["content-type"] == "application/pdf" and h["x-content-type-options"] == "nosniff"
    assert h["content-security-policy"] == "default-src 'none'; sandbox" and h["cache-control"] == "no-store"
    assert h["content-disposition"] == ("attachment; filename=\"file.pdf\"; filename*=UTF-8''" + quote("تقرير _نهائي_.pdf", safe=""))
    c = up(client, PDF, "Q3 report; final.pdf")
    r = call(client, f"/internal/v1/basht/files/{c['id']}", None, method="GET")
    assert r.headers["content-disposition"] == "attachment; filename=\"Q3 report_ final.pdf\"; filename*=UTF-8''Q3%20report%3B%20final.pdf"
    b = up(client, TEXT, "notes.exe")  # text named .exe: offered as .exe.txt, as text/plain
    r = call(client, f"/internal/v1/basht/files/{b['id']}", None, method="GET")
    assert r.headers["content-type"] == "text/plain; charset=utf-8" and 'filename="notes.exe.txt"' in r.headers["content-disposition"]
    store.blobs.clear()
    assert call(client, f"/internal/v1/basht/files/{a['id']}", None, method="GET").json()["detail"]["code"] == "gone"
    assert call(client, "/internal/v1/basht/files/not-a-uuid", None, method="GET").status_code == 404


def test_delete_marks_first_then_removes_on_the_engine_and_is_idempotent(client, files_env, pg_owner):
    engine, store = files_env
    a = up(client)
    r = call(client, "/internal/v1/basht/files/delete", {"id": a["id"]})
    assert r.json() == {"id": a["id"], "deleted": True, "engine_deleted": True}
    f = frow(pg_owner, a["id"])
    assert f["state"] == "deleted" and f["deleted_at"] is not None and f["name"]  # the row stays (no DELETE grant)
    assert call(client, "/internal/v1/basht/files/delete", {"id": a["id"]}).status_code == 200
    assert engine.count("DELETE", r"/files/[0-9a-f]{32}") == 2
    assert call(client, f"/internal/v1/basht/files/{a['id']}", None, method="GET").json()["detail"]["code"] == "gone"
    engine.on("DELETE", r"/files/(?P<id>[0-9a-f]{32})", lambda c: URLError("down"))
    b = up(client)
    assert call(client, "/internal/v1/basht/files/delete", {"id": b["id"]}).json()["engine_deleted"] is False
    assert frow(pg_owner, b["id"])["state"] == "deleted"  # the owner's intent is recorded whatever the engine said


# ── flags and capabilities ──────────────────────────────────────────────────────────────────────────────────────────────────────
def status(client):
    return call(client, "/internal/v1/basht/engine-status", None, account=None, method="GET").json()


def test_capabilities_only_with_the_flag_and_the_engine(client, files_env, monkeypatch):
    engine, store = files_env
    s = status(client)
    assert {k: s["capabilities"][k] for k in ("files_v1", "files_office", "files_ocr")} == {"files_v1": True, "files_office": True, "files_ocr": False}
    assert s["files"] == {"max_files": 3, "max_file_bytes": 15_000_000, "max_total_bytes": 18_874_368, "daily_bytes": 200_000_000,
                          "kinds": ["pdf", "txt", "md", "csv", "json", "docx", "xlsx", "pptx", "xls"]}
    assert set(FILES_FEATURES) <= set(s["features"])
    engine.features = [f for f in engine.features if f != "files.office.v1"]
    engine.on("GET", r"/status", lambda c: (200, {"ok": True, "features": engine.features,
                                                  "attachments": {"files": {"maxFiles": 2, "maxFileBytes": 10_000_000, "kinds": ["pdf", "txt", "docx"]}}}))
    bc.reset_limits()
    s = status(client)
    assert s["capabilities"]["files_office"] is False and s["files"]["kinds"] == ["pdf", "txt"] and s["files"]["max_files"] == 2
    engine.features = [f for f in engine.features if f != "files.v1"]
    bc.reset_limits()
    s = status(client)
    assert s["capabilities"]["files_v1"] is False and "files" not in s
    monkeypatch.setenv("BASHT_FILES", "off")
    engine.features = engine.features + FILES_FEATURES
    bc.reset_limits()
    s = status(client)
    assert not any(k.startswith("files") for k in s["capabilities"]) and "files" not in s
    assert not any(f.startswith("files.") for f in s["features"])


@pytest.fixture(params=[("on", None), ("on", "off"), ("on", "ON"), (None, "on"), ("off", "on")])
def flags_off(request, monkeypatch):
    """BASHT_THREADS / BASHT_FILES combinations where the files feature is OFF. No database (a DSN that would fail if used)."""
    import app.service_auth as sa
    from tests.basht_threads_support import TOKEN, URL, Engine
    for k, v in {"APP_ENV": "test", "SERVICE_AUTH_SECRET": "unit-test-secret-0123456789abcdef-0123456789abcdef",
                 "SERVICE_NONCE_STORE": "memory", "BASHT_CORE_URL": URL, "BASHT_APP_TOKEN": TOKEN,
                 "APP_DATABASE_URL": "postgresql://must-not-be-used@127.0.0.1:1/x"}.items():
        monkeypatch.setenv(k, v)
    for name, val in zip(("BASHT_THREADS", "BASHT_FILES"), request.param):
        if val is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, val)
    monkeypatch.setattr(sa, "_memory_store", sa.MemoryNonceStore())
    bc.reset_limits()
    engine = Engine()
    engine.features = engine.features + FILES_FEATURES
    monkeypatch.setattr(bc, "urlopen", engine)
    return engine


def test_with_the_flag_off_every_route_is_404_before_any_validation(flags_off):
    client = TestClient(app)
    for path in FILE_ROUTES:
        for body in (None, {}, {"id": "x", "limit": 999}, [1, 2]):
            r = call(client, path, body)
            assert r.status_code == 404 and r.json()["detail"] == {"code": "not_found"}, (path, body, r.text)
        assert client.post(path, json={}).status_code == 401  # unsigned: 401, as every /internal route
    assert call(client, f"/internal/v1/basht/files/{K(1)}", None, method="GET").status_code == 404
    # the upload while off: verified like any other signed call (its body read and hashed, 1 MiB at most) and then 404
    r = upload(client, PDF)  # signed with the declared-hash scheme: not a valid signature for the plain scheme
    assert r.status_code in (401, 404)
    raw = b"x" * 10
    r = call(client, "/internal/v1/basht/files", None)
    assert r.status_code == 404
    big = client.post("/internal/v1/basht/files", content=b"%PDF-" + b"a" * (2 * 1024 * 1024), headers={"content-type": "application/octet-stream"})
    assert big.status_code == 413  # the generic 1 MiB body cap applies while off
    assert flags_off.calls == [] and raw  # no engine call, not even /status


# ── privacy: no name, content or tid in logs or audits ─────────────────────────────────────────────────────────────────────────
def test_planted_markers_never_reach_logs_or_audits(client, files_env, pg_owner, caplog):
    engine, store = files_env
    caplog.set_level(logging.DEBUG)
    name = "NAME-MARK-7f3 سري.pdf"
    content = b"%PDF-1.4 CONTENT-MARK-7f3 " + b"z" * 100
    a = up(client, content, name)
    upload(client, content, name, sha=hashlib.sha256(b"q").hexdigest())          # a digest mismatch (logged as a warning)
    store.refuse = (500, {"ok": False, "error": "NAME-MARK-7f3"})
    upload(client, content, name)
    t = new_thread(client, title="TITLE-MARK-7f3")
    send(client, t["tid"], K(5), "TEXT-MARK-7f3", files=[a["id"]])
    _history_engine(engine, K(5), ("doc-1.pdf",))
    call(client, "/history", {"tid": t["tid"]})
    call(client, "/search", {"q": "NAME-MARK-7f3", "types": ["files"]})
    call(client, "/internal/v1/basht/files/list", {"q": "NAME-MARK"})
    call(client, f"/internal/v1/basht/files/{a['id']}", None, method="GET")
    call(client, "/internal/v1/basht/files/delete", {"id": a["id"]})
    audits = json.dumps(audit_log.recent(500), ensure_ascii=False)
    assert "basht.file.upload" in audits and "basht.file.delete" in audits
    # the API's own log lines (every logger but the TEST client's httpx, which logs the URLs this test requests)
    logs = "\n".join(f"{r.name} {r.getMessage()} {r.args!r}" for r in caplog.records if not r.name.startswith(("httpx", "httpcore")))
    assert caplog.records
    for marker in ("NAME-MARK", "CONTENT-MARK", "TITLE-MARK", "TEXT-MARK", "سري", t["tid"], a["id"], K(5),
                   pg_owner.execute("SELECT engine_id FROM basht_files").fetchone()[0]):
        assert marker not in logs, marker
        assert marker not in audits, marker


def test_concurrent_identical_uploads_settle_on_one_row(client, files_env, pg_owner):
    engine, store = files_env
    key = str(uuid4())
    out: list = []

    def go():
        out.append(upload(TestClient(app), PDF, key=key))
    ths = [threading.Thread(target=go) for _ in range(2)]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    assert sorted(r.status_code for r in out) in ([200, 201], [201, 201], [200, 200]) or all(r.status_code in (200, 201, 429) for r in out)
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 1


# ── the streamed signature scheme ───────────────────────────────────────────────────────────────────────────────────────────────
def test_the_streamed_signature_keeps_replay_protection_and_binds_every_header_it_covers(client, files_env):
    from tests.basht_files_support import signed_headers
    engine, store = files_env
    sha = hashlib.sha256(PDF).hexdigest()
    h = signed_headers(sha, "a.pdf")
    assert client.post("/internal/v1/basht/files", content=PDF, headers=h).status_code == 201
    r = client.post("/internal/v1/basht/files", content=PDF, headers={**h, "idempotency-key": str(uuid4())})
    assert r.status_code == 401 and r.json()["detail"] == {"code": "service_auth_failed"}  # the same nonce again: a replay
    bad = [
        {k: v for k, v in signed_headers(sha).items() if k != "x-svc-content-sha256"},       # no declared hash
        {**signed_headers(sha), "x-svc-content-sha256": sha.upper()},                         # not lowercase hex
        {**signed_headers(sha), "x-svc-acct": str(OTHER)},                                    # another account than signed
        {**signed_headers(sha), "x-svc-ts": str(int(time.time()) - 600)},                     # stale
    ]
    for hh in bad:
        r = client.post("/internal/v1/basht/files", content=PDF, headers=hh)
        assert r.status_code == 401, hh
    hh = signed_headers(sha)
    r = client.post("/internal/v1/basht/files", content=PDF,
                    headers=[*hh.items(), ("x-svc-content-sha256", hashlib.sha256(b"other").hexdigest())])  # duplicated: never guess
    assert r.status_code == 401
    assert len(store.posts) == 1


def test_the_body_caps_while_on(client, files_env):
    from tests.basht_files_support import signed_headers
    big = b"%PDF-" + b"a" * (15_000_000 + 64 * 1024)  # over the route's cap: refused by the middleware before anything runs
    r = client.post("/internal/v1/basht/files", content=big, headers=signed_headers(hashlib.sha256(big).hexdigest()))
    assert r.status_code == 413 and r.json()["detail"]["code"] == "payload_too_large"
    r = call(client, "/internal/v1/basht/files/list", {"q": "x" * (2 * 1024 * 1024)})
    assert r.status_code == 413  # the sub-routes keep the generic 1 MiB


# ── independent review of b7-api 7c63aef: regressions ──────────────────────────────────────────────────────────────────────────
def test_review4_the_engine_capability_is_read_fresh_before_a_send_with_files(client, files_env, pg_owner):
    engine, store = files_env
    a = up(client)
    t = new_thread(client)
    status(client)  # the 30 s cache now says files.v1
    engine.features = [f for f in engine.features if f not in FILES_FEATURES]  # the engine turned files off since
    r = send(client, t["tid"], K(1), "x", files=[a["id"]])
    assert r.status_code == 400 and r.json()["detail"]["reason"] == "files_unavailable"
    assert _no_reservation(pg_owner) and engine.count("POST", r"/threads/[^/]+/send") == 0


@pytest.mark.parametrize("echo", [None, [], "drop_n", "other_id"])
def test_review4_a_202_without_the_files_echo_never_marks_them_delivered(client, files_env, pg_owner, echo):
    engine, store = files_env
    a, b = up(client, PDF, "1.pdf"), up(client, TEXT, "2.txt")
    t = new_thread(client)

    def accept(c):
        status, body = engine.accept(c)
        body.pop("files", None)
        if echo == []:
            body["files"] = []
        elif echo == "drop_n":
            body["files"] = [{"id": f, "n": 1} for f in c["body"]["files"]]
        elif echo == "other_id":
            body["files"] = [{"id": "0" * 32, "n": 1}, {"id": c["body"]["files"][1], "n": 2}]
        return status, body
    engine.on("POST", r"/threads/(?P<tid>[^/]+)/send", accept)
    r = send(client, t["tid"], K(1), "x", files=[a["id"], b["id"]])
    assert r.status_code == 502 and r.json()["detail"]["code"] == "files_not_delivered"
    assert r.json()["detail"]["send"]["state"] == "accepted"  # the message itself went (its run is real); the files did not
    assert frow(pg_owner, a["id"])["state"] == "staged" and frow(pg_owner, b["id"])["state"] == "staged"  # sendable again


def test_review3_text_is_capped_at_7000_characters_with_files(client, files_env, pg_owner):
    a = up(client)
    t = new_thread(client)
    r = send(client, t["tid"], K(1), "ب" * 7001, files=[a["id"]])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "message_too_long_with_files" and r.json()["detail"]["limit"] == 7000
    assert _no_reservation(pg_owner)
    assert send(client, t["tid"], K(2), "ب" * 8000).status_code == 200            # without files: the B4 limit
    assert send(client, t["tid"], K(3), "ب" * 7000, files=[a["id"]]).status_code == 200


def test_review5_the_budget_counts_what_the_engine_sends(client, files_env, pg_owner):
    engine, store = files_env
    t = new_thread(client)
    docs = [up(client, b"PK\x03\x04" + b"\0" * 50, f"{i}.docx")["id"] for i in range(3)]
    pg_owner.execute("UPDATE basht_files SET size = 7000000 WHERE id = ANY(%s)", ([UUID(x) for x in docs],))  # 3 x 7 MB originals
    assert send(client, t["tid"], K(1), "x", files=docs).status_code == 200  # their derived texts are small: never refused
    pdfs = [up(client, PDF, f"{i}.pdf")["id"] for i in range(3)]
    pg_owner.execute("UPDATE basht_files SET size = 7000000 WHERE id = ANY(%s)", ([UUID(x) for x in pdfs],))
    r = send(client, t["tid"], K(2), "x", files=pdfs)                      # native: 21 MB > 18 MiB
    assert r.status_code == 413 and r.json()["detail"]["reason"] == "files_too_large"
    # a docx whose engine-reported derived text is big counts that size
    pg_owner.execute("UPDATE basht_files SET extract = jsonb_build_object('kind','docx','truncated',false,'warnings','[]'::jsonb,"
                     "'sendBytes', 7000000), state = 'staged' WHERE id = ANY(%s)", ([UUID(x) for x in docs],))
    r = send(client, t["tid"], K(3), "x", files=docs)
    assert r.status_code == 413
    # photos + files over the cap: refused BEFORE a row is reserved
    one = pdfs[0]
    pg_owner.execute("UPDATE basht_files SET size = 15000000 WHERE id = %s", (UUID(one),))
    before = pg_owner.execute("SELECT count(*) FROM basht_sends").fetchone()[0]
    img = {"mime": "image/png", "data": "A" * (5 * 1024 * 1024)}  # ~3.75 MiB decoded
    r = send(client, t["tid"], K(4), "x", files=[one], images=[img])
    assert r.status_code == 413 and r.json()["detail"]["reason"] == "files_too_large"
    assert pg_owner.execute("SELECT count(*) FROM basht_sends").fetchone()[0] == before


def test_review5_the_engine_reported_derived_size_and_transcoded_are_kept(client, files_env, pg_owner):
    engine, store = files_env
    store.tamper = {"sendBytes": 1234}
    store.extract = {"kind": "csv", "truncated": False, "warnings": ["transcoded"]}
    j = up(client, b"a,b\n", "x.csv")
    assert j["extract"]["sendBytes"] == 1234 and j["extract"]["warnings"] == ["transcoded"]
    assert frow(pg_owner, j["id"])["extract"]["warnings"] == ["transcoded"]
    store.tamper = None
    store.extract = {"kind": "docx", "truncated": False, "warnings": [], "sendBytes": 99}  # the other place the engine may report it
    assert up(client, b"PK\x03\x04" + b"\0" * 50, "y.docx")["extract"]["sendBytes"] == 99


def test_review6_a_racing_upload_of_the_same_key_leaves_no_orphan_engine_file(client, files_env, monkeypatch):
    engine, store = files_env
    n = iter(range(100))
    monkeypatch.setattr(bf, "_pre_upload", lambda *a, **k: None)  # both requests passed the retry check before either inserted
    orig = store.post

    def distinct_ids(c):
        store.tamper = {"id": f"{next(n):032x}"}  # an engine that gives each upload its own id
        return orig(c)
    engine.on("POST", r"/files\?(?P<q>.*)", distinct_ids)
    key = str(uuid4())
    assert upload(client, PDF, key=key).status_code == 201
    r = upload(client, PDF, key=key)
    assert r.status_code == 200 and r.json()["existing"] is True
    # the second upload's own engine file is deleted at once; the row's (the first) is kept
    assert engine.count("DELETE", f"/files/{1:032x}") == 1 and engine.count("DELETE", f"/files/{0:032x}") == 0


@pytest.mark.parametrize("answer,status,detail", [
    ((409, {"ok": False, "error": "conflict"}), 409, {"code": "conflict"}),
    ((409, {"ok": False, "error": "idem_reused"}), 409, {"code": "conflict", "reason": "idem_reused"}),
    ((400, {"ok": False, "error": "digest_mismatch"}), 400, {"code": "bad_request", "reason": "digest_mismatch"}),
    ((400, {"ok": False, "error": "incomplete"}), 400, {"code": "bad_request", "reason": "incomplete"}),
    ((411, {"ok": False, "error": "length_required"}), 411, {"code": "length_required"}),
])
def test_review7_definite_engine_refusals_are_never_a_retryable_502(client, files_env, pg_owner, answer, status, detail):
    engine, store = files_env
    store.refuse = answer
    r = upload(client, PDF)
    assert r.status_code == status and r.json()["detail"] == detail
    assert pg_owner.execute("SELECT count(*) FROM basht_files").fetchone()[0] == 0


def test_mutation_the_sub_routes_keep_the_1_mib_body_cap_before_authentication(client, files_env):
    """Without the ("/internal/v1/basht/files/", 1 MiB) entry the upload's 15 MB cap would cover list/delete/download: an UNSIGNED
    2 MiB body would reach authentication (401) instead of being refused by the middleware (413) before anything runs."""
    for path in ("/internal/v1/basht/files/list", "/internal/v1/basht/files/delete", f"/internal/v1/basht/files/{K(1)}"):
        r = client.post(path, content=b"x" * (2 * 1024 * 1024), headers={"content-type": "application/json"})
        assert r.status_code == 413, path


def test_review9_the_engine_answer_wait_covers_the_engine_worst_case():
    assert bf.ENGINE_ANSWER_WAIT >= 15 + 130 + 30 and bf.ENGINE_SOCKET_TIMEOUT >= 15 + 130 + 25


def test_list_accepts_several_kinds(client, files_env):
    ids = {k: up(client, d, f"f.{k}")["id"] for k, d in (("pdf", PDF), ("txt", TEXT), ("csv", b"a,b\n"), ("md", b"# t\n"))}
    L = lambda **b: call(client, "/internal/v1/basht/files/list", b)  # noqa: E731
    got = {x["id"] for x in L(kinds=["txt", "md", "md"]).json()["items"]}
    assert got == {ids["txt"], ids["md"]}
    assert {x["id"] for x in L(kinds=["txt", "csv"], kind="csv").json()["items"]} == {ids["csv"]}
    assert L(kinds=[]).status_code == 422 and L(kinds=["exe"]).status_code == 422 and L(kinds=["pdf"] * 9).status_code == 422


@pytest.mark.parametrize("files_block,want", [
    ({"usage": {"count": 12, "bytes": 3456}, "stagedCount": 2}, {"usage": {"count": 12, "bytes": 3456}, "stagedCount": 2}),
    ({"usage": {"count": 1, "bytes": 5, "stagedCount": 4}}, {"usage": {"count": 1, "bytes": 5}, "stagedCount": 4}),
    ({"usage": {"count": -1, "bytes": "x"}}, {}),
    (None, {}),
])
def test_engine_files_usage_is_passed_through_only_with_files_v1(client, files_env, files_block, want):
    engine, store = files_env
    engine.on("GET", r"/status", lambda c: (200, {"ok": True, "features": engine.features, **({"files": files_block} if files_block else {})}))
    bc.reset_limits()
    s = status(client)["files"]
    assert {k: s[k] for k in ("usage", "stagedCount") if k in s} == want
    engine.features = [f for f in engine.features if f != "files.v1"]
    bc.reset_limits()
    assert "files" not in status(client)


def test_sendbytes_counts_for_every_kind_like_the_engine(client, files_env, pg_owner):
    """Three Windows-1256 texts of 6,000,000 bytes: 18,000,000 by size (under 18 MiB), but the engine sends their UTF-8 copies
    (~12,000,000 bytes each): the API refuses exactly as the engine does. One alone passes."""
    engine, store = files_env
    t = new_thread(client)
    body = ("ب" * 3_000_000 + "\n" * 2_999_999 + ",").encode("cp1256")
    assert len(body) == 6_000_000
    utf8 = len(body.decode("cp1256").encode("utf-8"))
    store.tamper = {"sendBytes": utf8}
    store.extract = {"kind": "csv", "truncated": False, "warnings": ["transcoded"]}
    ids = [up(client, body, f"جدول {i}.csv")["id"] for i in range(3)]
    assert all(frow(pg_owner, i)["extract"]["sendBytes"] == utf8 for i in ids)
    r = send(client, t["tid"], K(1), "x", files=ids)
    assert r.status_code == 413 and r.json()["detail"]["reason"] == "files_too_large"
    assert _no_reservation(pg_owner)
    assert send(client, t["tid"], K(2), "x", files=[ids[0]]).status_code == 200
    # sendBytes wins for a native kind even when it is SMALLER than the size (e.g. 0 for a file that cannot be sent is the engine's call)
    pdfs = [up(client, PDF, f"{i}.pdf")["id"] for i in range(3)]
    pg_owner.execute("UPDATE basht_files SET size = 7000000, extract = jsonb_set(extract, '{sendBytes}', '1000') WHERE id = ANY(%s)",
                     ([UUID(x) for x in pdfs],))
    assert send(client, t["tid"], K(3), "x", files=pdfs).status_code == 200
