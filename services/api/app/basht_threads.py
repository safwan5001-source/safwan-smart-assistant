"""BASHT batch 4 (P2-B4-2): independent conversations ("threads") and the send state machine, behind the API flag BASHT_THREADS.

    BFF (owner session) --HMAC + account--> /internal/v1/basht/threads/* (this module) --BASHT_APP_TOKEN--> engine /app/v1/threads/*
                                                       |
                                                       +--> PostgreSQL basht_threads / basht_sends (migration 0007, RLS)

Rules (plan v2.2 §3.5, §4, §5; engine contract docs/BASHT_APP_BRIDGE.md "B4" at openclaw-railway-template 7fc95c5):
- OFF unless BASHT_THREADS is exactly "on". Off, every route here is 404 right after the service signature (unsigned = 401 like every
  /internal route): no body is acted on, no database, no engine call; and every pre-existing route behaves exactly as before.
- Every route needs a signed call WITH an acting account (the owner session's account, x-svc-acct): none = 403
  owner_session_required. Rows are read and written only inside owner_transaction (RLS); a thread of another account is 404.
- The engine must advertise sessions.multi.v1 and send.ws.v1 in its /status (cached 30 s, app/basht_chat.py); an older engine is
  404 threads_unavailable here, before any engine call. A 404 from a /threads route of the engine (the 30 s window after an engine
  rollback) drops that cache.
- The legacy conversation (tid "legacy", the existing app conversation) is bound to the APPROVED OWNER account: the database's
  owner rule (basht_is_owner(), = auth_ensure_owner()), with owner login configured. Nobody else can claim, read or write it.
- Sends (plan §4, A1): the reservation is COMMITTED before the engine is called, once per client_msg_id (unique per account and
  across accounts). A repeated POST never calls the engine again: it returns the stored state. Only the engine's closed list of
  definite refusals is "not sent"; everything else (no answer, 502 outcome_unknown, 409 already_sent, any other status or body) is
  `unknown` and is NEVER retried automatically. `unknown` is settled by a read-only reconciliation or by the owner's explicit
  resend (a separate route, same id, its own rules). At most one engine dispatch per account is in flight at a time, enforced
  under a database lock (several API workers may run): the engine's own one-run cap then decides.
- Audits carry the action, the state and the thread kind ("legacy" | "t") only: never a title, text, tid or client_msg_id.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from uuid import UUID, uuid4, uuid5

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import arabic_query
from . import basht_chat as bc
from . import basht_media as bm
from . import snippet_redact
from .audit import audit_log
from .auth.owner import config as owner_config
from .basht_signing import engine_request
from .config import Settings, get_settings
from .db.connection import DatabaseUnavailable, connect_runtime
from .db.scope import owner_transaction
from .service_auth import ServiceCall, require_service_call, require_service_call_media

log = logging.getLogger("safwan.basht.threads")

# ── the engine contract (tests/fixtures/basht-threads-contract.json is the engine's own record; tests compare) ──────────────────
THREAD_FEATURES = bc.THREAD_FEATURES                     # ("sessions.multi.v1", "send.ws.v1", "events.thread.v1")
REQUIRED_FEATURES = ("sessions.multi.v1", "send.ws.v1")  # without both, threads are unsupported (an older engine: its routes are 404)
# The ONLY answers that mean "not sent": the engine's closed list (src/thread-keys.js DEFINITE_REFUSALS), each with its status.
# Anything else is unknown. `already_sent` is deliberately absent: the id may well have been sent.
DEFINITE_REFUSALS: dict[str, int] = {"busy": 409, "busy_unknown": 503, "archived": 409, "conflict": 409, "cold": 409,
                                     "engine_starting": 503, "not_written": 503, "bad_request": 400, "command_not_allowed": 400,
                                     "too_large": 413}
ALREADY_SENT = "already_sent"
NEVER_RESEND = ("conflict", "command_not_allowed", "bad_request", "too_large")  # a refusal that a resend can never fix
RESEND_REASONS = ("refusal_final", "window", "session_changed", "reconcile_incomplete", "already_received", "other_thread",
                  "precheck_failed", "state", "closed")
# The engine's reasons that are FINAL for one id (src/app-bridge-threads.js resend route): resending this id can never succeed, so
# the API records it (resend_closed) and never offers that resend again. reconcile_incomplete / precheck_failed may pass later.
FINAL_RESEND_REASONS = ("refusal_final", "window", "session_changed", "other_thread", "already_received")
# Review M-7: 400 bad_request is definite only with a validation reason the engine's send/resend routes emit (thread routes'
# bad(res, reason) and parseImages errors); the router's catch-all answers a bare 400 bad_request for anything it caught.
BAD_REQUEST_REASONS = ("bad_tid", "bad_client_msg_id", "bad_message", "too_many_images", "unsupported_image", "bad_request",
                       "bad_original_at", "bad_session", "bad_refusal")
# A resend of a DEFINITE refusal is a NEW send (review I-1): its id is derived from the refused one, so a repeated click is the same
# successor (never a second dispatch), and it is unique like any client_msg_id.
SUCCESSOR_NS = UUID("6261736b-7474-4864-8000-737563636573")
ACKS = ("started", "in_flight", "ok")
RUN_STATUSES = ("running", "queued", "done", "error", "stopped", "unknown")
RESEND_WINDOW = timedelta(hours=24)

# ── keys: rejected, never normalised (Python's UUID() accepts braces, URNs and uppercase: the pattern comes first) ─────────────
LEGACY_TID = "legacy"
LEGACY_ID = UUID("6c656761-6379-4000-8000-000000000000")  # 0007: the one legacy row has this id
TID_RE = re.compile(r"[0-9a-f]{32}")
CLIENT_MSG_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
BOOT_RE = re.compile(r"[0-9a-f]{12}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
RESUMED_RUN_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
MSG_ID_RE = re.compile(r"[A-Za-z0-9_-]{6,100}")

# ── limits ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
MAX_THREADS = 500            # not hidden, per account
CREATES_PER_HOUR = 30
MAX_PINS = 5                 # enforced by the database (trigger basht_threads_pin_limit); the legacy thread counts when pinned
RESERVE_STALE = timedelta(seconds=60)  # a reservation older than this with no outcome is `unknown` (the worker died mid-call)
SEND_TIMEOUT = 45.0          # per socket operation (urllib); the engine's send route: cap 4 s + pre-check 3 s + describe + ack 15 s + ~1 s
MAX_ATTEMPTS = 1000          # = the attempt column's CHECK (0007)
SEND_DEADLINE = 50.0         # the WHOLE send/resend call (review I-3): past it the answer is ignored (unknown), always < RESERVE_STALE
READ_TIMEOUT = 15.0
SETTINGS_TIMEOUT = bc.SETTINGS_TIMEOUT
RESET_TIMEOUT = bm.RESET_TIMEOUT
SEARCH_TIMEOUT = bm.SEARCH_TIMEOUT
MEDIA_TIMEOUT = bm.MEDIA_TIMEOUT
STATE_TTL = 15.0
MAX_MESSAGE = bc.MAX_MESSAGE
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 6 * 1024 * 1024   # the write link's per-image limit (engine hello maxImageBytes, production default 6 MiB)
MAX_IMAGES_TOTAL = bm.MAX_IMAGES_TOTAL
MAX_SEND_BODY = 19 * 1024 * 1024    # = service_auth.MAX_MEDIA_BODY_BYTES (body_limit.py has the same entry for the two send paths)
PIN_LIMIT_TEXT = "يمكن تثبيت 5 محادثات كحد أقصى. ألغِ تثبيت إحداها أولًا"
LEGACY_TITLE = "المحادثة الأساسية"
AUTO_TITLES_VAR = "BASHT_THREAD_AUTO_TITLES"  # D-B4-8: excerpt titles only when the owner opts in ("on")
_MONTHS = ("يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر")
_RIYADH = timezone(timedelta(hours=3))  # the owner's clock (no DST)
# advisory-lock namespaces (pg_advisory_xact_lock(ns, hashtext(account))); 7710071 is the pin trigger's (0007)
LOCK_SEND, LOCK_CREATE = 7710072, 7710073  # 7710073 is also taken by the visible-limit trigger (0007)
# the legacy reset holds this one EXCLUSIVELY (session-level, across its engine call); a legacy send or resend takes it SHARED in
# its reservation transaction, without waiting: a reset in progress = 409 busy (legacy); a committed reservation = no reset
LOCK_LEGACY_RESET = 7710074
RESET_LOCK_WAIT = "5s"     # how long a reset waits for reservation transactions in progress (they last milliseconds)

router = APIRouter(prefix="/internal/v1/basht/threads", include_in_schema=False)

# test seams (no-ops in production): called inside the reservation transaction, after the checks and before the insert
_hooks: dict[str, Callable[[], None]] = {}
_state_lock = threading.Lock()
_state_cache: dict[tuple[UUID, str], tuple[float, dict]] = {}


def forget_state(account: UUID, *tids: str | None) -> None:
    """PR #72 (Codex P2): drop the cached engine state (/state, 15 s) of these conversations of this account. Called whenever a
    send or resend of the account was dispatched or refused as busy: a cached "idle" read before that moment must never be served
    after it (the M-5 follower would stop on it while the run goes on)."""
    with _state_lock:
        for tid in tids:
            if tid:
                _state_cache.pop((account, tid), None)


def reset_caches() -> None:
    with _state_lock:
        _state_cache.clear()
    _hooks.clear()


def _hook(name: str) -> None:
    fn = _hooks.get(name)
    if fn is not None:
        fn()


# ── gates ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _no(status: int, code: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, **extra})


def _flag_on(settings: Settings) -> None:
    if not settings.basht_threads:
        raise _no(404, "not_found")


def _read_state_on(settings: Settings) -> None:
    """B6-2: the read-state route exists only with BASHT_READ_STATE=on (and BASHT_THREADS): off, it is 404 like every thread route with
    its flag off, and nothing reads migration 0008's table (which may not be applied yet)."""
    if not (settings.basht_threads and settings.basht_read_state):
        raise _no(404, "not_found")


def gate(settings: Settings = Depends(get_settings), call: ServiceCall = Depends(require_service_call)) -> ServiceCall:
    """Every route: the service signature FIRST (an unsigned call is 401 like every /internal route), then the flag: off = 404
    before anything else (no body is acted on, no database, no engine)."""
    _flag_on(settings)
    return call


def gate_read_state(settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)) -> ServiceCall:
    """B6-2, a DEPENDENCY so it runs before the body is validated: with BASHT_READ_STATE off the answer is 404 whatever the body is
    (a 400/422 would tell a caller the route exists)."""
    _read_state_on(settings)
    return call


def gate_media(settings: Settings = Depends(get_settings), call: ServiceCall = Depends(require_service_call_media)) -> ServiceCall:
    """The same for the two routes whose signed JSON may carry photos (send, resend: up to 19 MiB, like /send-media)."""
    _flag_on(settings)
    return call


def _account(call: ServiceCall) -> UUID:
    if call.account_id is None:
        raise _no(403, "owner_session_required")
    return call.account_id


def _forget_status() -> None:
    with bc._lock:  # noqa: SLF001 - the shared engine-status cache of app/basht_chat.py
        bc._status_cache.clear()  # noqa: SLF001


def _capable(*, engine_call: bool) -> None:
    """The engine advertises the thread capabilities (cached /status). An engine without them: 404 threads_unavailable.
    A status that cannot be read: 503 for a route that calls the engine; a database-only route (list, create, patch) proceeds."""
    if not bc.configured():
        raise _no(503, "basht_unconfigured")
    raw, failed, _fresh, _age = bc._engine_status_raw()  # noqa: SLF001
    if failed or not isinstance(raw, dict):
        if engine_call:
            raise _no(503, "basht_unavailable")
        return
    feats = raw.get("features") if isinstance(raw.get("features"), list) else []
    if not all(f in feats for f in REQUIRED_FEATURES):
        raise _no(404, "threads_unavailable")


def threads_mode(settings: Settings) -> str:
    """'off' (flag off, or no engine configured), 'on' (the engine has threads), 'old' (it has not), 'unknown' (status unreadable)."""
    if not settings.basht_threads or not bc.configured():
        return "off"
    raw, failed, _fresh, _age = bc._engine_status_raw()  # noqa: SLF001
    if failed or not isinstance(raw, dict):
        return "unknown"
    feats = raw.get("features") if isinstance(raw.get("features"), list) else []
    return "on" if all(f in feats for f in REQUIRED_FEATURES) else "old"


def threads_active(settings: Settings) -> bool:
    """Flag on AND the engine has threads (used by the legacy /new refusal). Never reads the engine while the flag is off."""
    if not settings.basht_threads or not bc.configured():
        return False
    raw, failed, _fresh, _age = bc._engine_status_raw()  # noqa: SLF001
    feats = raw.get("features") if not failed and isinstance(raw, dict) and isinstance(raw.get("features"), list) else []
    return all(f in feats for f in REQUIRED_FEATURES)


# ── database ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@contextmanager
def _db(settings: Settings) -> Iterator[psycopg.Connection]:
    if not settings.database_url:
        raise _no(503, "unavailable")
    try:
        conn = connect_runtime(settings.database_url, production=settings.is_production, application_name="safwan-basht-threads")
    except DatabaseUnavailable:
        raise _no(503, "unavailable") from None
    try:
        # review M-9: the lock design (advisory locks, then a fresh read of what others committed) relies on READ COMMITTED
        conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        yield conn
    except psycopg.Error as e:
        log.warning("basht threads db error: %s", type(e).__name__)
        raise _no(503, "unavailable") from None
    finally:
        conn.close()


@contextmanager
def _scoped(conn: psycopg.Connection, account: UUID) -> Iterator[psycopg.Connection]:
    """One transaction under the account's RLS scope; a disabled (or unknown) account is refused inside it, and so is any account
    that is not the APPROVED OWNER (review M-8: the conversations live in the owner's own engine agent): 404, as for the legacy row."""
    with owner_transaction(conn, account):
        row = conn.execute("SELECT disabled_at IS NULL, basht_is_owner(%s) FROM accounts WHERE id = %s", (account, account)).fetchone()
        if not row or row[0] is not True:
            raise _no(403, "forbidden")
        if row[1] is not True or not owner_bound(get_settings()):
            raise _not_found()
        yield conn


def _lock(conn: psycopg.Connection, ns: int, account: UUID) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (ns, str(account)))


_COLS = "id, legacy, title, title_source, pinned_at, archived_at, hidden_at, last_activity_at, last_read_at, created_at, version"


@dataclass(frozen=True)
class Thread:
    id: UUID
    legacy: bool
    title: str
    title_source: str
    pinned_at: datetime | None
    archived_at: datetime | None
    hidden_at: datetime | None
    last_activity_at: datetime
    last_read_at: datetime | None
    created_at: datetime
    version: int

    @property
    def tid(self) -> str:
        return LEGACY_TID if self.legacy else self.id.hex

    @property
    def kind(self) -> str:
        return "legacy" if self.legacy else "t"


def _ms(v: datetime | None) -> int | None:
    return int(v.timestamp() * 1000) if v is not None else None


def unread_state(t: Thread, read_at: datetime | None) -> tuple[int | None, bool]:
    """(effective last read in ms, unread). B6-2: a conversation is read up to the LATER of its read mark (basht_thread_reads) and the
    older basht_threads.last_read_at (the PATCH `read`). unread = it has activity (past its creation) newer than that; compared in
    milliseconds, the unit the app sees and sends back (so a mark taken from `last_activity_at` clears it). Never read + activity =
    unread; no activity at all (an empty conversation) = read."""
    marks = [m for m in (read_at, t.last_read_at) if m is not None]
    last = max(marks) if marks else None
    activity, created = int(t.last_activity_at.timestamp() * 1000), int(t.created_at.timestamp() * 1000)
    read = int(last.timestamp() * 1000) if last is not None else None
    return read, activity > created and (read is None or activity > read)


def backfill_reads(conn: psycopg.Connection) -> None:
    """B6-2, inside _scoped(): the first time read state is used for this account (it has NO read row at all) every conversation it
    already has is marked read up to its last activity, so switching the flag on does not show hundreds of old conversations as unread.
    One statement, idempotent (ON CONFLICT DO NOTHING; two workers racing insert the same rows), and free afterwards: the NOT EXISTS
    is a single index probe on the account's rows (RLS shows this account's only). A conversation created later has no row yet, so
    activity in it that the owner has not seen shows as unread. Both the list and /read call it first (a /read must not be the one
    row that stops the backfill)."""
    conn.execute("INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) "
                 "SELECT t.account_id, t.id, t.last_activity_at FROM basht_threads t "
                 "WHERE NOT EXISTS (SELECT 1 FROM basht_thread_reads r) "
                 "ON CONFLICT (thread_id) DO NOTHING")


def thread_view(t: Thread, read_at: datetime | None = None, *, read_state: bool = False) -> dict[str, Any]:
    """`read_state` (B6-2, list only, flag on): adds `unread` and makes `last_read_at` the effective one; flag off: the old shape."""
    if read_state:
        last, unread = unread_state(t, read_at)
        return {**thread_view(t), "last_read_at": last, "unread": unread}
    return {"tid": t.tid, "legacy": t.legacy, "title": t.title, "title_source": t.title_source,
            "pinned": t.pinned_at is not None, "pinned_at": _ms(t.pinned_at), "archived": t.archived_at is not None,
            "archived_at": _ms(t.archived_at), "hidden": t.hidden_at is not None, "hidden_at": _ms(t.hidden_at),
            "last_activity_at": _ms(t.last_activity_at), "last_read_at": _ms(t.last_read_at), "created_at": _ms(t.created_at),
            "version": t.version}


def _row(r: Any) -> Thread | None:
    return Thread(*r) if r else None


def parse_tid(tid: Any) -> str:
    """'legacy' or exactly 32 lowercase hex; anything else 400 bad_tid (never repaired)."""
    if isinstance(tid, str) and (tid == LEGACY_TID or TID_RE.fullmatch(tid)):
        return tid
    raise _no(400, "bad_request", reason="bad_tid")


def parse_client_msg_id(v: Any) -> UUID:
    if isinstance(v, str) and CLIENT_MSG_ID_RE.fullmatch(v):
        return UUID(v)
    raise _no(400, "bad_request", reason="bad_client_msg_id")


def owner_bound(settings: Settings) -> bool:
    """Owner login is configured: the only way an account reaches this module with a verified owner session."""
    return owner_config(settings)["owner_auth"] is True


def ensure_legacy(conn: psycopg.Connection, account: UUID, settings: Settings) -> Thread | None:
    """The legacy row of THIS account, claiming it first when this account is the approved owner and nobody holds it yet.
    Must run inside _scoped(). Fail closed: no owner login, not the owner, or already bound to another account -> None.
    Binding is decided by the database (the INSERT policy basht_threads_legacy_owner + the global single-legacy index), so a race
    between two accounts, or this check being skipped, cannot bind it to anyone but the owner."""
    t = _row(conn.execute(f"SELECT {_COLS} FROM basht_threads WHERE legacy", ()).fetchone())
    if t is not None:
        return t
    if not owner_bound(settings):
        return None
    if conn.execute("SELECT basht_is_owner(%s)", (account,)).fetchone()[0] is not True:
        return None
    try:
        with conn.transaction():  # a savepoint: a refused claim leaves the outer transaction usable
            conn.execute("INSERT INTO basht_threads (account_id, id, legacy, title, title_source) VALUES (%s, %s, true, %s, 'default') "
                         "ON CONFLICT DO NOTHING", (account, LEGACY_ID, LEGACY_TITLE))
    except psycopg.errors.InsufficientPrivilege:  # the policy refused (not the owner after all): fail closed
        return None
    return _row(conn.execute(f"SELECT {_COLS} FROM basht_threads WHERE legacy", ()).fetchone())


def find_thread(conn: psycopg.Connection, account: UUID, tid: str, settings: Settings, *, include_hidden: bool = False,
                lock: bool = False) -> Thread | None:
    """One owned thread by tid (inside _scoped). Hidden = not found unless asked for. Another account's thread: None (404)."""
    if tid == LEGACY_TID:
        t = ensure_legacy(conn, account, settings)
        if t is not None and lock:
            t = _row(conn.execute(f"SELECT {_COLS} FROM basht_threads WHERE legacy FOR UPDATE", ()).fetchone())
    else:
        t = _row(conn.execute(f"SELECT {_COLS} FROM basht_threads WHERE id = %s AND NOT legacy" + (" FOR UPDATE" if lock else ""),
                              (UUID(hex=tid),)).fetchone())
    if t is None or (t.hidden_at is not None and not include_hidden):
        return None
    return t


def _not_found() -> HTTPException:
    return _no(404, "not_found")


def default_title(now: datetime | None = None) -> str:
    d = (now or datetime.now(timezone.utc)).astimezone(_RIYADH)
    return f"محادثة · {d.day} {_MONTHS[d.month - 1]}"


# B4-sec M-3 / m-2: characters that show nothing on their own. Default_Ignorable_Code_Point (Unicode DerivedCoreProperties: soft
# hyphen, joiners, bidi marks and isolates, variation selectors, Hangul fillers, tags…; Python's unicodedata has no such property,
# so its ranges are listed), plus the Braille blank U+2800. Combining marks (Mn, Me), format (Cf) and whitespace are checked by
# category. apps/web/server/basht-threads.ts applies the same rule with \p{Default_Ignorable_Code_Point}.
_DEFAULT_IGNORABLE = ((0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
                      (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
                      (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF))
_BLANK = frozenset((0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800))


def visible_char(ch: str) -> bool:
    o = ord(ch)
    if ch.isspace() or o in _BLANK or unicodedata.category(ch) in ("Cc", "Cf", "Mn", "Me"):
        return False
    return not any(a <= o <= b for a, b in _DEFAULT_IGNORABLE)


def clean_title(v: str) -> str:
    """Stored as typed (whitespace runs collapsed). Refused: empty, over 80, control characters, and (B4-sec M-3, m-2) a title with
    nothing visible in it: at least one character must show (see visible_char)."""
    t = " ".join(v.split())
    if not 1 <= len(t) <= 80 or any(unicodedata.category(ch) == "Cc" for ch in t):
        raise _no(400, "bad_request", reason="bad_title")
    if not any(visible_char(ch) for ch in t):
        raise _no(400, "bad_request", reason="bad_title")
    return t


# ── the engine ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Answer:
    """One engine answer: the HTTP status and the JSON body; status None = no HTTP answer at all (timeout, reset, refused).
    `refused` (B4-sec I-1): the TCP connection itself was refused (ECONNREFUSED at connect): not one byte of the request was sent."""
    status: int | None
    body: Any
    refused: bool = False


def _connect_refused(e: BaseException) -> bool:
    """ECONNREFUSED, which TCP reports only for a connection attempt that never got established (the peer answered the SYN with
    a reset): nothing of the request can have been written. A reset, a timeout or a broken pipe AFTER connecting is never this.
    urllib wraps the socket error in URLError(reason); http.client opens the connection lazily, inside the request."""
    reason = e.reason if isinstance(e, URLError) and not isinstance(e, HTTPError) else e
    return isinstance(reason, ConnectionRefusedError)


def engine_json(method: str, path: str, body: dict | None = None, *, timeout: float = READ_TIMEOUT, deadline: float | None = None) -> Answer:
    """One call to the engine's bridge, never retried, never following redirects (bc.urlopen). Every failure is an Answer.
    `deadline` bounds the WHOLE call (urllib's timeout is per socket operation): past it this returns "no answer" (unknown) and
    whatever the call answers later is dropped."""
    if deadline is not None:
        box: dict[str, Answer] = {}
        th = threading.Thread(target=lambda: box.setdefault("a", engine_json(method, path, body, timeout=timeout)), daemon=True)
        th.start()
        th.join(deadline)
        return box.get("a", Answer(None, None))
    cfg = bc._config()  # noqa: SLF001
    if cfg is None:
        return Answer(None, None)
    base, token = cfg
    data = json.dumps(body).encode() if body is not None else None
    req = engine_request(base, path, method=method, data=data,
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "basht-app/1",
                                  **({"Content-Type": "application/json"} if data is not None else {})})
    try:
        with bc.urlopen(req, timeout=timeout) as res:  # noqa: S310 - https only, checked in bc._config
            raw = res.read(bc.MAX_BYTES + 1)
            status = getattr(res, "status", None) or 200
    except HTTPError as e:
        try:
            raw = e.read(64 * 1024)
        except Exception:  # noqa: BLE001 - an unreadable error body is still that status
            raw = b""
        status = e.code
    except (URLError, TimeoutError, OSError, ValueError) as e:
        return Answer(None, None, refused=_connect_refused(e))
    if len(raw) > bc.MAX_BYTES:
        return Answer(status, None)
    try:
        j = json.loads(raw) if raw else None
    except ValueError:
        j = None
    if status == 404 and path.startswith("/threads") and isinstance(j, dict) and j.get("error") == "not_found":
        _forget_status()  # perhaps an engine rolled back to one without threads: re-read its capabilities
    return Answer(status, j)


def _err(a: Answer) -> str | None:
    e = a.body.get("error") if isinstance(a.body, dict) else None
    return e if isinstance(e, str) and TOKEN_RE.fullmatch(e) else None


def _engine_fail(a: Answer, allowed: tuple[str, ...] = ()) -> HTTPException:
    """A non-2xx answer of a READ or settings route as a fixed code (never engine text)."""
    if a.status is None:
        return _no(502, "basht_unavailable")
    code = _err(a)
    if code in allowed:
        return _no(a.status if a.status in (400, 404, 409, 413) else 400, code)
    if a.status == 404:
        return _no(404, "not_found")
    if a.status == 503 and code == "link_down":
        return _no(409, "link_down")
    if a.status == 503 and code == "not_available":
        return _no(400, "model_control_unavailable")
    if a.status == 409 and code == "busy":
        bt = busy_thread(a.body.get("busyThread"))
        return _no(409, "busy", **({"busy_thread": bt} if bt else {}))
    return _no(502, "basht_unavailable")


def busy_thread(v: Any) -> str | None:
    return v if isinstance(v, str) and (v == LEGACY_TID or TID_RE.fullmatch(v)) else None


@dataclass(frozen=True)
class Outcome:
    state: str                 # accepted | rejected | unknown
    refusal: str | None = None
    boot: str | None = None
    session_sha256: bytes | None = None
    extra: dict | None = None


def classify_send(a: Answer, client_msg_id: str, tid: str) -> Outcome:
    """THE send classification (plan §3.3 N7 + the engine's closed list). Accepted only for a well-formed 202 for exactly this id
    and thread; a definite refusal only for a code AND status of the closed list; EVERYTHING else is unknown."""
    j = a.body if isinstance(a.body, dict) else {}
    if a.status is None and a.refused:
        # B4-sec I-1: the engine could not even be connected to (a deploy or restart window): nothing was written, so this is the
        # engine's own definite refusal `not_written` (resendable as a NEW send), never `unknown`
        return Outcome("rejected", refusal="not_written", extra={"reason": "connect_refused"})
    if a.status == 202:
        boot, sha = j.get("boot"), j.get("sessionSha256")
        if (j.get("ok") is True and j.get("runId") == client_msg_id and j.get("thread") == tid and j.get("ack") in ACKS
                and isinstance(boot, str) and BOOT_RE.fullmatch(boot) and (sha is None or (isinstance(sha, str) and SHA_RE.fullmatch(sha)))):
            return Outcome("accepted", boot=boot, session_sha256=bytes.fromhex(sha) if sha else None, extra={"ack": j["ack"]})
        return Outcome("unknown", extra={"reason": "unexpected_answer"})
    code = _err(a)
    if code == "bad_request" and j.get("reason") not in BAD_REQUEST_REASONS:
        code = None  # the router's catch-all, not the send route's validation: unknown
    if a.status is not None and code in DEFINITE_REFUSALS and DEFINITE_REFUSALS[code] == a.status:
        extra: dict[str, Any] = {}
        if code == "busy" and (bt := busy_thread(j.get("busyThread"))):
            extra["busy_thread"] = bt
        ra = j.get("retryAfterMs")
        if code == "engine_starting" and isinstance(ra, int) and not isinstance(ra, bool) and 0 < ra <= 600_000:
            extra["retry_after_ms"] = ra
        reason = j.get("reason")
        if isinstance(reason, str) and TOKEN_RE.fullmatch(reason):
            extra["reason"] = reason
        return Outcome("rejected", refusal=code, extra=extra)
    if code == ALREADY_SENT:
        return Outcome("unknown", extra={"reason": ALREADY_SENT})
    reason = j.get("reason") if code == "outcome_unknown" else None
    return Outcome("unknown", extra={"reason": reason if isinstance(reason, str) and TOKEN_RE.fullmatch(reason)
                                     else ("no_answer" if a.status is None else "unexpected_answer")})


# ── message checks (before anything is reserved: a refusal here leaves no row) ─────────────────────────────────────────────
class ImageIn(BaseModel):
    mime: str = Field(min_length=1, max_length=40)
    # B4-sec M-1: bounded by the route's body limit (19 MiB), not below it: a photo over the per-image limit is refused by
    # check_message as 413 too_large (image_too_large), a definite refusal, never as a 422
    data: str = Field(min_length=4, max_length=MAX_SEND_BODY)


def command_refusal(text: str) -> bool:
    """Defence in depth, the engine's filter (src/thread-keys.js commandRefusal): leading whitespace and format/bidi marks (Cf) are
    ignored, then a leading '/' (slash command) or '!' followed by anything (bash) is refused."""
    i = 0
    while i < len(text) and (text[i].isspace() or text[i] in " ﻿" or unicodedata.category(text[i]) == "Cf"):
        i += 1
    return text[i:i + 1] in ("/", "!")


def check_message(message: str, images: list[ImageIn], n_files: int = 0) -> None:
    if any("\ud800" <= ch <= "\udfff" for ch in message):  # a lone UTF-16 surrogate (JSON "\ud800"): not text, and not encodable
        raise _no(400, "bad_request", reason="bad_message")
    if (not message.strip() and not images and not n_files) or bc.utf16_len(message) > MAX_MESSAGE:
        raise _no(400, "bad_request", reason="bad_message")
    if command_refusal(message):
        raise _no(400, "command_not_allowed")
    total = 0
    for img in images:
        if img.mime not in bm.IMAGE_TYPES:
            raise _no(400, "bad_request", reason="unsupported_image")
        if len(img.data) % 4 or not bm._B64_RE.fullmatch(img.data):  # noqa: SLF001
            raise _no(400, "bad_request", reason="bad_image")
        size = bm._decoded_size(img.data)  # noqa: SLF001
        if size > MAX_IMAGE_BYTES:
            raise _no(413, "too_large", reason="image_too_large")
        total += size
    if total > MAX_IMAGES_TOTAL:
        raise _no(413, "too_large", reason="images_too_large")


def body_sha256(tid: str, message: str, images: list[ImageIn], files: list[UUID] | None = None) -> bytes:
    """What a send IS (never its text): the thread, the exact text, each image's hash and (B7) the attached file ids in order. Same id
    + different body = conflict. Without files the canonical form is exactly the B4 one (rows stored before B7 keep matching)."""
    parts: list[Any] = [tid, message, [hashlib.sha256(i.data.encode()).hexdigest() for i in images]]
    if files:
        parts.append([str(f) for f in files])
    canon = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).digest()


# ── sends ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_SEND_COLS = ("client_msg_id, thread_id, state, body_sha256, run_id, engine_boot, refusal, engine_session_sha256, created_at, updated_at, "
              "attempt, supersedes, resend_closed")


@dataclass(frozen=True)
class Send:
    client_msg_id: UUID
    thread_id: UUID
    state: str
    body_sha256: bytes
    run_id: str | None
    engine_boot: str | None
    refusal: str | None
    engine_session_sha256: bytes | None
    created_at: datetime
    updated_at: datetime
    attempt: int
    supersedes: UUID | None
    resend_closed: str | None


def _send(r: Any) -> Send | None:
    if not r:
        return None
    return Send(r[0], r[1], r[2], bytes(r[3]), r[4], r[5], r[6], bytes(r[7]) if r[7] is not None else None, r[8], r[9], r[10], r[11], r[12])


def successor(k: UUID) -> UUID:
    return uuid5(SUCCESSOR_NS, str(k))


def resend_offered(s: Send) -> bool:
    """Whether the app may offer «أرسل الآن» for this send at all (the 24 h window aside)."""
    if s.state == "rejected":
        return s.refusal not in NEVER_RESEND
    return s.state == "unknown" and s.resend_closed is None


def send_view(s: Send, tid: str, extra: dict | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"client_msg_id": str(s.client_msg_id), "tid": tid, "state": s.state, "created_at": _ms(s.created_at),
                           "updated_at": _ms(s.updated_at)}
    if s.run_id:
        out["run_id"] = s.run_id
    if s.refusal:
        out["refusal"] = s.refusal
    if s.supersedes:
        out["supersedes"] = str(s.supersedes)
    if s.state == "superseded":
        out["superseded_by"] = str(successor(s.client_msg_id))
    if s.resend_closed:
        out["resend_closed"] = s.resend_closed
    if resend_offered(s) and datetime.now(timezone.utc) - s.created_at <= RESEND_WINDOW:
        out["resend_until"] = _ms(s.created_at + RESEND_WINDOW)
    return {**out, **(extra or {})}


def _get_send(conn: psycopg.Connection, k: UUID, *, lock: bool = False) -> Send | None:
    return _send(conn.execute(f"SELECT {_SEND_COLS} FROM basht_sends WHERE client_msg_id = %s" + (" FOR UPDATE" if lock else ""),
                              (k,)).fetchone())


def _expire_reservation(conn: psycopg.Connection, k: UUID) -> None:
    """A reservation with no outcome after RESERVE_STALE: its engine call may or may not have happened -> unknown (never "unsent")."""
    conn.execute("UPDATE basht_sends SET state = 'unknown', updated_at = now() WHERE client_msg_id = %s AND state = 'reserved' "
                 "AND updated_at < now() - %s", (k, RESERVE_STALE))


def _in_flight(conn: psycopg.Connection, k: UUID) -> str | None:
    """Another dispatch of this account is in flight (a fresh reservation): the thread it targets, else None. Under LOCK_SEND."""
    r = conn.execute("SELECT t.legacy, t.id, t.hidden_at IS NOT NULL FROM basht_sends s JOIN basht_threads t "
                     "ON t.account_id = s.account_id AND t.id = s.thread_id "
                     "WHERE s.state = 'reserved' AND s.updated_at >= now() - %s AND s.client_msg_id <> %s LIMIT 1",
                     (RESERVE_STALE, k)).fetchone()
    if r is None:
        return None
    return LEGACY_TID if r[0] else ("other" if r[2] else r[1].hex)


def _no_reset_running(conn: psycopg.Connection, account: UUID, t: Thread) -> None:
    """Inside a reservation transaction of the LEGACY conversation: a legacy reset in progress (it holds LOCK_LEGACY_RESET) makes
    this send busy at once, never a wait; holding the lock SHARED until commit makes the reset wait for (and then see) this row."""
    if t.legacy and conn.execute("SELECT pg_try_advisory_xact_lock_shared(%s, hashtext(%s))", (LOCK_LEGACY_RESET, str(account))).fetchone()[0] is not True:
        raise _no(409, "busy", busy_thread=LEGACY_TID)


def _record(conn: psycopg.Connection, account: UUID, k: UUID, o: Outcome, *, from_states: tuple[str, ...], attempt: int,
            closed: str | None = None, files: bool = False) -> None:
    """The outcome of ONE engine call, in its own transaction. Written only for the ATTEMPT that made the call (review I-3: a late
    answer of an earlier call can never overwrite a newer reservation of the same id) and the state that call started from."""
    with _scoped(conn, account):
        if o.state == "accepted":
            r = conn.execute("UPDATE basht_sends SET state = 'accepted', run_id = %s, engine_boot = %s, refusal = NULL, "
                             "engine_session_sha256 = COALESCE(%s, engine_session_sha256), updated_at = now() "
                             "WHERE client_msg_id = %s AND attempt = %s AND state = ANY(%s) RETURNING thread_id",
                             (str(k), o.boot, o.session_sha256, k, attempt, [*from_states, "unknown"])).fetchone()
            if r is not None:
                conn.execute("UPDATE basht_threads SET last_activity_at = GREATEST(last_activity_at, now()) WHERE id = %s", (r[0],))
        elif o.state == "rejected":
            r = conn.execute("UPDATE basht_sends SET state = 'rejected', refusal = %s, updated_at = now() WHERE client_msg_id = %s "
                             "AND attempt = %s AND state = ANY(%s) RETURNING 1", (o.refusal, k, attempt, list(from_states))).fetchone()
            if r is not None and files:  # B7: a definite refusal: nothing reached the gateway, so its files can be sent again
                from . import basht_files as bf
                bf.release_rejected(conn, k)
        else:
            conn.execute("UPDATE basht_sends SET state = 'unknown', resend_closed = COALESCE(resend_closed, %s), updated_at = now() "
                         "WHERE client_msg_id = %s AND attempt = %s AND state = ANY(%s)", (closed, k, attempt, list(from_states)))


def _audit(action: str, kind: str, **fields: Any) -> None:
    audit_log.record(f"basht.thread.{action}", kind=kind, **{k: v for k, v in fields.items() if v is not None})


# ── request bodies ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
class TidBody(BaseModel):
    tid: str = Field(min_length=1, max_length=40)


class ListBody(BaseModel):
    tab: str = Field("active", pattern=r"^(active|archived|hidden)$")
    cursor: str | None = Field(None, max_length=200)
    limit: int = Field(30, ge=1, le=50)


class CreateBody(BaseModel):
    tid: str | None = Field(None, min_length=32, max_length=32)
    title: str | None = Field(None, min_length=1, max_length=200)


class PatchBody(TidBody):
    version: int | None = Field(None, ge=1, lt=2**62)
    title: str | None = Field(None, min_length=1, max_length=200)
    auto_title: str | None = Field(None, min_length=1, max_length=200)
    pinned: bool | None = None
    archived: bool | None = None
    hidden: bool | None = None
    read: bool | None = None


class SendBody(TidBody):
    client_msg_id: str = Field(min_length=1, max_length=40)
    message: str = Field("", max_length=MAX_MESSAGE * 2)
    images: list[ImageIn] = Field(default_factory=list, max_length=MAX_IMAGES)
    # B7: ids of the owner's staged files (POST /internal/v1/basht/files), <= 3, in the order attached. Checked in the route (closed
    # refusals, never a 422); refused outright (400 files_unavailable) while BASHT_FILES is off or the engine lacks files.v1.
    files: list[Any] = Field(default_factory=list, max_length=20)


class SendRef(TidBody):
    client_msg_id: str = Field(min_length=1, max_length=40)


class RunRef(TidBody):
    run_id: str = Field(min_length=1, max_length=40)


class HistoryBody(TidBody):
    limit: int = Field(50, ge=1, le=100)
    before: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{6,100}(?:\.[A-Za-z0-9_-]{6,100})?$")
    # B6 (E2): a window centred on this message (a search hit). Shape-checked in the route (400 bad_cursor, not a 422); never with `before`.
    around: str | None = Field(None, max_length=200)


class MediaBody(TidBody):
    msg: str = Field(min_length=6, max_length=100)
    ref: str = Field(min_length=32, max_length=32)


class ReadBody(TidBody):
    upto_ms: int | None = Field(None, ge=0, lt=10**13)  # milliseconds since the epoch; default "now"; never later than now


class StateBody(BaseModel):
    tids: list[str] = Field(min_length=1, max_length=100)


SEARCH_SOURCES = ("app", "whatsapp_owner", "main")
SEARCH_BUDGET = 4.0        # B6-1: seconds for ALL the engine calls of one search (the variants run one after the other), the typed query included
SEARCH_MIN_CALL = 0.5      # a variant is only started with at least this much of the budget left
SEARCH_CALL_CAP = 8.0      # no single engine call of a v2 search waits longer than this (or than what is left of the budget)
SEARCH_LIMIT = 25


class SearchBody(BaseModel):
    q: str = Field(min_length=1, max_length=200)
    # B6-1 (all optional: the old body {q} is the same request as before). `sources` default: all three; sources other than "app" are
    # used only when search_v2 is active (BASHT_SEARCH_V2 on AND the engine advertises search.scope.v2), else silently dropped.
    sources: list[Literal["app", "whatsapp_owner", "main"]] | None = Field(None, max_length=3)
    from_ms: int | None = Field(None, ge=0, lt=10**13)
    to_ms: int | None = Field(None, ge=0, lt=10**13)
    limit: int = Field(SEARCH_LIMIT, ge=1, le=SEARCH_LIMIT)
    # B7 (optional; absent = ["messages"], the request as before): "files" searches the owner's file NAMES in the database (Arabic
    # variants), only while BASHT_FILES is on; with types present every result carries `type`.
    types: list[Literal["messages", "files"]] | None = Field(None, min_length=1, max_length=2)


class ModelSet(TidBody):
    model: str = Field(min_length=1, max_length=200)


class ThinkingSet(TidBody):
    level: str = Field(min_length=1, max_length=40)


class FastSet(TidBody):
    mode: str = Field(pattern=r"^(on|off|default)$")


# ── the list, create, patch (database only) ────────────────────────────────────────────────────────────────────────────────────
def _cursor_out(tab: str, at: datetime, tid: UUID) -> str:
    raw = json.dumps({"b": tab, "t": at.isoformat(), "i": str(tid)}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _cursor_in(tab: str, v: str) -> tuple[datetime, UUID]:
    try:
        j = json.loads(base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)))
        if not isinstance(j, dict) or not isinstance(j.get("t"), str) or not isinstance(j.get("i"), str):
            raise ValueError  # review M-3: e.g. {"i": 5}
        at, tid = datetime.fromisoformat(j["t"]), UUID(j["i"])
        if j["b"] != tab or at.tzinfo is None:
            raise ValueError
        return at, tid
    except (ValueError, KeyError, TypeError, AttributeError, binascii.Error):
        raise _no(400, "bad_request", reason="bad_cursor") from None


_TABS = {
    "active": ("hidden_at IS NULL AND archived_at IS NULL AND pinned_at IS NULL", "last_activity_at"),
    "archived": ("archived_at IS NOT NULL AND hidden_at IS NULL", "archived_at"),
    "hidden": ("hidden_at IS NOT NULL", "hidden_at"),
}


@router.post("/list")
def list_threads(body: ListBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """Owned conversations from the database only (plan F-I11). Active: every pinned one first (pinned_at ASC: the oldest pin on
    top, so the list never jumps), then by last activity. Archived and recently-deleted (hidden) are their own tabs. Keyset cursor."""
    account = _account(call)
    _capable(engine_call=False)
    where, col = _TABS[body.tab]
    after = _cursor_in(body.tab, body.cursor) if body.cursor else None
    with _db(settings) as conn, _scoped(conn, account):
        if body.tab == "active":
            ensure_legacy(conn, account, settings)
        pinned = ([_row(r) for r in conn.execute(f"SELECT {_COLS} FROM basht_threads WHERE pinned_at IS NOT NULL ORDER BY pinned_at, id").fetchall()]
                  if body.tab == "active" and after is None else [])
        q = f"SELECT {_COLS} FROM basht_threads WHERE {where}"
        args: list[Any] = []
        if after is not None:
            q += f" AND ({col}, id) < (%s, %s)"
            args += [after[0], after[1]]
        q += f" ORDER BY {col} DESC, id DESC LIMIT %s"
        rows = [_row(r) for r in conn.execute(q, (*args, body.limit + 1)).fetchall()]
        reads: dict[UUID, datetime] = {}
        if settings.basht_read_state:  # B6-2: the read marks of the conversations on this page (flag off: migration 0008 is never touched)
            backfill_reads(conn)
            ids = [t.id for t in (*pinned, *rows) if t]
            reads = dict(conn.execute("SELECT thread_id, last_read_at FROM basht_thread_reads WHERE thread_id = ANY(%s)", (ids,)).fetchall())
    more = len(rows) > body.limit
    rows = rows[: body.limit]
    nxt = None
    if more and rows:
        last = rows[-1]
        nxt = _cursor_out(body.tab, getattr(last, col), last.id)
    return {"tab": body.tab, "threads": [thread_view(t, reads.get(t.id), read_state=settings.basht_read_state) for t in pinned + rows if t],
            "next_cursor": nxt}


@router.post("/get")
def get_thread(body: TidBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """One conversation (for `?c=<tid>`): owned and not hidden, else 404; a hidden one answers 404 with hidden:true for its owner."""
    account = _account(call)
    tid = parse_tid(body.tid)
    _capable(engine_call=False)
    with _db(settings) as conn, _scoped(conn, account):
        t = find_thread(conn, account, tid, settings, include_hidden=True)
    if t is None:
        raise _not_found()
    if t.hidden_at is not None:
        raise _no(404, "not_found", hidden=True)
    return {"thread": thread_view(t)}


@router.post("/read")
def mark_read(body: ReadBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate_read_state)):
    """B6-2: the owner has read this conversation up to `upto_ms` (default: now; later than now is clamped to the DATABASE's now).
    The mark only moves forward (GREATEST here, and a trigger in the database behind it): an older or repeated call changes nothing.
    A conversation of another account, a hidden one or an unknown tid is 404 exactly like every other thread route. Audited as
    kind + status only: never the tid."""
    account = _account(call)
    tid = parse_tid(body.tid)
    _capable(engine_call=False)
    with _db(settings) as conn, _scoped(conn, account):
        t = find_thread(conn, account, tid, settings)
        if t is None:
            raise _not_found()
        backfill_reads(conn)
        r = conn.execute(
            "INSERT INTO basht_thread_reads (account_id, thread_id, last_read_at) "
            "VALUES (%s, %s, LEAST(COALESCE(to_timestamp(%s::double precision / 1000.0), now()), now())) "
            "ON CONFLICT (thread_id) DO UPDATE SET last_read_at = GREATEST(basht_thread_reads.last_read_at, EXCLUDED.last_read_at) "
            "RETURNING last_read_at", (account, t.id, body.upto_ms)).fetchone()
    last, unread = unread_state(t, r[0])
    _audit("read", t.kind, status="ok")
    return {"tid": tid, "last_read_at": last, "unread": unread}


@router.post("/create")
def create_thread(body: CreateBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """A new conversation. It starts on the engine's DEFAULT model (nothing is sent to the engine until its first message). Its
    title is «محادثة · <التاريخ>» unless the owner names it. `tid` (32 hex) makes a retried create idempotent."""
    account = _account(call)
    _capable(engine_call=False)
    if body.tid is not None and not TID_RE.fullmatch(body.tid):
        raise _no(400, "bad_request", reason="bad_tid")
    tid = UUID(hex=body.tid) if body.tid else uuid4()
    if tid == LEGACY_ID:
        raise _no(409, "tid_taken")
    title, source = (clean_title(body.title), "owner") if body.title else (default_title(), "default")
    with _db(settings) as conn, _scoped(conn, account):
        existing = find_thread(conn, account, tid.hex, settings, include_hidden=True) if body.tid else None
        if existing is not None:
            return {"thread": thread_view(existing), "created": False}
        _lock(conn, LOCK_CREATE, account)
        n_visible, n_hour = conn.execute("SELECT count(*) FILTER (WHERE hidden_at IS NULL), count(*) FILTER (WHERE created_at > now() - interval '1 hour') "
                                         "FROM basht_threads WHERE NOT legacy").fetchone()
        if n_visible >= MAX_THREADS:
            raise _no(409, "thread_limit")
        if n_hour >= CREATES_PER_HOUR:
            raise _no(429, "rate_limited")
        try:
            with conn.transaction():
                r = conn.execute(f"INSERT INTO basht_threads (account_id, id, title, title_source) VALUES (%s, %s, %s, %s) "
                                 f"ON CONFLICT DO NOTHING RETURNING {_COLS}", (account, tid, title, source)).fetchone()
        except psycopg.errors.CheckViolation as e:
            if e.diag.constraint_name == "basht_threads_visible_limit":
                raise _no(409, "thread_limit") from None
            raise
        if r is None:  # the id exists: this account's (a retried create) or another's (never shown)
            t = find_thread(conn, account, tid.hex, settings, include_hidden=True)
            if t is None:
                raise _no(409, "tid_taken")
            return {"thread": thread_view(t), "created": False}
    _audit("create", "t", status="ok")
    return {"thread": thread_view(_row(r)), "created": True}


def _auto_titles_on() -> bool:
    return os.environ.get(AUTO_TITLES_VAR) == "on"


@router.post("/patch")
def patch_thread(body: PatchBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """Column-level changes. Title, archive and hide need `version` (409 version_conflict otherwise). Pin, unpin and read do not
    (they are idempotent); pin may be 409 pin_limit (a limit, not a conflict). Archive and hide clear the pin; restore never re-pins.
    The legacy conversation can be archived, never hidden. There is no delete."""
    account = _account(call)
    tid = parse_tid(body.tid)
    _capable(engine_call=False)
    versioned = body.title is not None or body.archived is not None or body.hidden is not None
    if not any(v is not None for v in (body.title, body.auto_title, body.pinned, body.archived, body.hidden, body.read)):
        raise _no(400, "bad_request", reason="nothing_to_change")
    if versioned and body.version is None:
        raise _no(400, "bad_request", reason="version_required")
    if body.auto_title is not None and not _auto_titles_on():
        raise _no(400, "bad_request", reason="auto_titles_off")
    # one assignment per column (Codex P2: archive + hide together used to assign pinned_at twice, which Postgres refuses)
    sets: dict[str, str] = {}
    args: dict[str, Any] = {}
    if body.title is not None:
        sets.update(title="%s", title_source="'owner'")
        args["title"] = clean_title(body.title)
    if body.archived is not None:
        sets["archived_at"] = "COALESCE(archived_at, now())" if body.archived else "NULL"
    if body.hidden is not None:
        sets["hidden_at"] = "COALESCE(hidden_at, now())" if body.hidden else "NULL"
    if body.archived is True or body.hidden is True:
        sets["pinned_at"] = "NULL"  # archive and hide clear the pin (a pin asked for in the same patch is ignored)
    elif body.pinned is not None:
        sets["pinned_at"] = "COALESCE(pinned_at, now())" if body.pinned else "NULL"
    if body.read:
        sets["last_read_at"] = "now()"
    with _db(settings) as conn, _scoped(conn, account):
        t = find_thread(conn, account, tid, settings, include_hidden=True, lock=True)
        if t is None:
            raise _not_found()
        if body.hidden is True and t.legacy:
            raise _no(409, "legacy_not_hideable")
        if body.pinned is True and body.archived is not True and body.hidden is not True:
            archived = t.archived_at is not None if body.archived is None else False
            hidden = t.hidden_at is not None if body.hidden is None else False
            if archived or hidden:
                raise _no(409, "not_active")
        if versioned and body.version != t.version:
            raise _no(409, "version_conflict", version=t.version)
        if body.hidden is False and t.hidden_at is not None and not t.legacy:
            # Codex P2 (c404dcb), after the version check (round-2 M-i): unhiding makes a conversation visible again: the same limit and lock as /create (and the trigger)
            _lock(conn, LOCK_CREATE, account)
            n_visible = conn.execute("SELECT count(*) FROM basht_threads WHERE NOT legacy AND hidden_at IS NULL").fetchone()[0]
            if n_visible >= MAX_THREADS:
                raise _no(409, "thread_limit")
        if body.auto_title is not None and t.title_source == "default" and "title" not in sets:  # never over a name the owner gave
            sets.update(title="%s", title_source="'auto'")
            args["title"] = clean_title(body.auto_title)
        if sets:
            try:
                with conn.transaction():
                    # every change but "read" moves the version (a read is not a conflict for another device's rename)
                    bump = ", version = version + 1" if set(sets) != {"last_read_at"} else ""
                    assign = ", ".join(f"{col} = {expr}" for col, expr in sets.items())
                    r = conn.execute(f"UPDATE basht_threads SET {assign}{bump} WHERE id = %s RETURNING {_COLS}",
                                     (*[args[c] for c in sets if c in args], t.id)).fetchone()
            except psycopg.errors.CheckViolation as e:
                if e.diag.constraint_name == "basht_threads_pin_limit":
                    raise _no(409, "pin_limit", message=PIN_LIMIT_TEXT) from None
                if e.diag.constraint_name == "basht_threads_visible_limit":
                    raise _no(409, "thread_limit") from None
                if e.diag.constraint_name == "basht_threads_legacy_not_hidden":
                    raise _no(409, "legacy_not_hideable") from None
                raise
            t = _row(r)
    _audit("patch", t.kind, status="ok")
    return {"thread": thread_view(t)}


# ── send, status, resend, abandon ──────────────────────────────────────────────────────────────────────────────────────────────
def _engine_send_body(body: SendBody | Any, k: str, engine_files: list[str] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"message": body.message, "clientMsgId": k}
    if body.images:
        out["images"] = [{"mime": i.mime, "data": i.data} for i in body.images]
    if engine_files:
        out["files"] = engine_files  # B7: the ENGINE's ids (never ours, never a name); the engine names them doc-1..3 in this order
    return out


MAX_MESSAGE_WITH_FILES = 7000  # review B7-3: the engine appends a footer (<= 900 characters) per turn with files; ~1,000 are reserved


def _send_files(body: SendBody, settings: Settings) -> list[UUID]:
    """B7: the `files` of a send/resend body, checked BEFORE anything is reserved (a refusal leaves no row). The engine's capability is
    read FRESH here (review B7-4: a 30 s cached status could still say files.v1 after the engine turned files off)."""
    if not body.files:
        return []
    from . import basht_files as bf
    if not settings.files_on:
        raise _no(400, "bad_request", reason="files_unavailable")  # never dropped silently; flag off: no engine read, no database
    ids = bf.parse_ids(body.files)
    if bc.utf16_len(body.message) > MAX_MESSAGE_WITH_FILES:
        raise _no(400, "message_too_long_with_files", limit=MAX_MESSAGE_WITH_FILES,
                  reason="with files the text may be at most 7000 characters (the engine adds a note about the files)")
    if not bc.configured() or not bf.fresh_engine_files():
        raise _no(400, "bad_request", reason="files_unavailable")  # never dropped silently
    return ids


def _image_bytes(body: SendBody) -> int:
    return sum(bm._decoded_size(i.data) for i in body.images)  # noqa: SLF001


def _files_not_delivered(conn: psycopg.Connection, account: UUID, k: UUID, s: Send | None, tid: str, t_kind: str) -> HTTPException:
    """Review B7-4: the engine accepted the turn but did not echo its files: they did NOT reach it. They are staged again (sendable),
    never marked delivered; the message itself was accepted (its run is real), which the answer says."""
    from . import basht_files as bf
    try:
        with _scoped(conn, account):
            bf.release_rejected(conn, k)
    except (psycopg.Error, HTTPException) as e:
        log.warning("basht thread send: files not released (%s)", type(e).__name__)
    _audit("send", t_kind, status="files_not_delivered")
    return _no(502, "files_not_delivered", **({"send": send_view(s, tid)} if s is not None else {}))


def _existing_answer(s: Send, tid: str, digest: bytes, thread_id: UUID) -> dict[str, Any]:
    if s.body_sha256 != digest or s.thread_id != thread_id:
        raise _no(409, "conflict")
    return {"send": send_view(s, tid), "existing": True}


@router.post("/send")
def send(body: SendBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate_media)):
    """One owner message into one conversation (plan §4).
    1. checks (shape, command filter, sizes): a refusal here leaves NO row;
    2. transaction 1, under the account's send lock: an existing row for this id is returned AS STORED (a repeated POST: never a
       second engine call); another fresh reservation in flight = 409 busy (no row); otherwise `reserved` is inserted and COMMITTED;
    3. ONE engine call, outside any transaction;
    4. transaction 2: the outcome (accepted / rejected(code) / unknown), conditional on the row still being `reserved`."""
    account = _account(call)
    tid = parse_tid(body.tid)
    k = parse_client_msg_id(body.client_msg_id)
    file_ids = _send_files(body, settings)
    check_message(body.message, body.images, len(file_ids))
    digest = body_sha256(tid, body.message, body.images, file_ids)
    _capable(engine_call=True)
    files: list[Any] = []
    with _db(settings) as conn:
        with _scoped(conn, account):
            t = find_thread(conn, account, tid, settings)
            if t is None:
                raise _not_found()
            _lock(conn, LOCK_SEND, account)
            _expire_reservation(conn, k)
            s = _get_send(conn, k)
            if s is not None:
                return _existing_answer(s, tid, digest, t.id)
            if t.archived_at is not None:
                raise _no(409, "thread_archived")
            if file_ids:
                from . import basht_files as bf
                files = bf.lock_for_send(conn, file_ids, image_bytes=_image_bytes(body))
            _no_reset_running(conn, account, t)
            bt = _in_flight(conn, k)
            if bt is not None:
                _audit("send", t.kind, status="busy")
                forget_state(account, tid, bt)
                raise _no(409, "busy", busy_thread=bt)
            if not bc._allow_send(time.monotonic()):  # noqa: SLF001 - the shared 20/min of every send path
                raise _no(429, "rate_limited")
            _hook("before_reserve")
            # updated_at = the real reservation time (round-2 M-g; now() would be this transaction's start): the stale bound counts from it.
            # created_at too (B4-sec m-4): reservations are made one at a time under LOCK_SEND, so the real time orders them as they were
            # made, which _session_before relies on; a transaction's start could be earlier than another's reservation it waited for
            r = conn.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256, created_at, updated_at) "
                             "VALUES (%s, %s, %s, %s, clock_timestamp(), clock_timestamp()) "
                             "ON CONFLICT DO NOTHING RETURNING client_msg_id", (account, k, t.id, digest)).fetchone()
            if r is None:  # a concurrent identical send won the insert, or the id belongs to another account
                s = _get_send(conn, k)
                if s is None:
                    raise _no(409, "conflict")
                return _existing_answer(s, tid, digest, t.id)
            if files:
                bf.bind(conn, files, t.id, k)  # in the reservation transaction: the files are this send's (or nothing is)
        # COMMITTED: from here on the engine may have the message, whatever happens to this process
        _hook("after_reserve")
        answer = engine_json("POST", f"/threads/{tid}/send", _engine_send_body(body, str(k), [f.engine_id for f in files]),
                             timeout=SEND_TIMEOUT, deadline=SEND_DEADLINE)
        o = classify_send(answer, str(k), tid)
        forget_state(account, tid, (o.extra or {}).get("busy_thread"))  # dispatched (or refused): the cached state is old news
        s = _record_safely(conn, account, k, o, from_states=("reserved",), attempt=1, files=bool(files))  # never a 503 for a call that happened
        if files and o.state == "accepted" and not bf.echo_ok(answer.body, files):
            raise _files_not_delivered(conn, account, k, s, tid, t.kind)
    _audit("send", t.kind, status=o.state, refusal=o.refusal, **({"files": len(files)} if files else {}))
    extra = {k2: v for k2, v in (o.extra or {}).items() if k2 in ("busy_thread", "retry_after_ms", "reason", "ack")}
    if files:
        extra["files"] = bf.send_files_view(files)
    if s is None:
        return _unrecorded(k, tid, o, extra)
    return {"send": send_view(s, tid, extra)}


NO_SEND = "no_send"


def _thread_send(conn: psycopg.Connection, account: UUID, tid: str, k: UUID, settings: Settings, *, lock: bool = False) -> tuple[Thread, Send]:
    """The send K of an owned, visible thread. Two DIFFERENT 404s (review B1): the thread itself is not there (hidden, another
    account's, unknown: a bare `not_found`, like every route; and like every route while the flag is off) versus the thread is
    there and this account has no record of K in it at all (`not_found {reason: no_send}`): only the latter proves that nothing
    was ever reserved for K here, so the app may conclude the message was never sent."""
    t = find_thread(conn, account, tid, settings)
    if t is None:
        raise _not_found()
    s = _get_send(conn, k, lock=lock)
    if s is None or s.thread_id != t.id:
        raise _no(404, "not_found", reason=NO_SEND)
    return t, s


@router.post("/sends/status")
def send_status(body: SendRef, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """The stored state of one send. A stale reservation becomes `unknown`; an `unknown` one is reconciled READ-ONLY with the engine
    ("<K>:user" in the transcript -> accepted, with the engine's current boot). Nothing is ever sent from here."""
    account = _account(call)
    tid = parse_tid(body.tid)
    k = parse_client_msg_id(body.client_msg_id)
    _capable(engine_call=False)
    reconcile: dict[str, Any] | None = None
    with _db(settings) as conn:
        with _scoped(conn, account):
            _expire_reservation(conn, k)
            t, s = _thread_send(conn, account, tid, k, settings)
        if s.state == "unknown" and threads_active(settings):
            a = engine_json("GET", f"/threads/{tid}/sends/{k}?since={_ms(s.created_at)}")
            j = a.body if a.status == 200 and isinstance(a.body, dict) else {}
            found, complete, boot = j.get("found") is True, j.get("complete") is True, j.get("boot")
            reconcile = {"found": found, "complete": complete}
            if found and isinstance(boot, str) and BOOT_RE.fullmatch(boot):
                _record(conn, account, k, Outcome("accepted", boot=boot), from_states=("unknown",), attempt=s.attempt)
                with _scoped(conn, account):
                    s = _get_send(conn, k) or s
    _audit("send_status", t.kind, status=s.state)
    return {"send": send_view(s, tid), **({"reconcile": reconcile} if reconcile is not None else {})}


def _record_safely(conn: psycopg.Connection, account: UUID, k: UUID, o: Outcome, **kw: Any) -> Send | None:
    """_record and the read-back, never raising (round-2 review I-B, as send() does): the engine call already happened, so a
    database error must not turn its answer into a 503. None = not recorded: the row turns `unknown` later (never "unsent")."""
    try:
        _record(conn, account, k, o, **kw)
        with _scoped(conn, account):
            return _get_send(conn, k)
    except (psycopg.Error, HTTPException) as e:
        log.warning("basht thread send: outcome not recorded (%s)", type(e).__name__)
        return None


def _unrecorded(k: UUID, tid: str, o: Outcome, extra: dict) -> dict[str, Any]:
    return {"send": {"client_msg_id": str(k), "tid": tid, "state": o.state, **({"refusal": o.refusal} if o.refusal else {}), **extra},
            "recorded": False}


def _reconcile(conn: psycopg.Connection, account: UUID, tid: str, s: Send) -> bool:
    """Read-only: is "<K>:user" in the conversation? Then the row becomes accepted with the engine's current boot. Never sends."""
    a = engine_json("GET", f"/threads/{tid}/sends/{s.client_msg_id}?since={_ms(s.created_at)}")
    j = a.body if a.status == 200 and isinstance(a.body, dict) else {}
    boot = j.get("boot")
    if j.get("found") is True and isinstance(boot, str) and BOOT_RE.fullmatch(boot):
        _record(conn, account, s.client_msg_id, Outcome("accepted", boot=boot), from_states=("unknown",), attempt=s.attempt)
        return True
    return False


def _session_before(conn: psycopg.Connection, t: Thread, s: Send) -> bytes | None:
    """B4-sec I-1: the engine session that `s` was sent into, when the API never learnt it (no answer: only an ACCEPTED send stores
    one). It is the session of this conversation's most recent send ACCEPTED BEFORE `s` was reserved (under RLS, inside _scoped).
    The engine's resend route compares it with the conversation's CURRENT session: unchanged = the session `s` would have landed in
    (its reconciliation is then conclusive); reset or replaced since = it still refuses (session_changed).
    Only a first dispatch of its own id (attempt 1, not a successor) is used: its answer came within SEND_DEADLINE of its reservation,
    and `s` could only be reserved after that (one dispatch in flight per account; a stale one is older than RESERVE_STALE). A
    same-id resend or a successor keeps the ORIGINAL created_at, so its session may have been read after `s`, possibly after a reset
    that `s` predates: never used. No such send: None (the engine then refuses, as before)."""
    r = conn.execute("SELECT engine_session_sha256 FROM basht_sends WHERE thread_id = %s AND client_msg_id <> %s AND created_at <= %s "
                     "AND engine_session_sha256 IS NOT NULL AND attempt = 1 AND supersedes IS NULL ORDER BY created_at DESC LIMIT 1",
                     (t.id, s.client_msg_id, s.created_at)).fetchone()
    return bytes(r[0]) if r else None


@router.post("/sends/resend")
def resend(body: SendBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate_media)):
    """The owner's «أرسل الآن» button ONLY (never automatic), within 24 h, never after a final refusal (plan §4, review I-1/I-2):
    - a DEFINITE refusal (`rejected`: nothing reached the gateway) is resent as a NEW send: a successor row with a new id derived
      from the refused one (`supersedes`), through the ordinary send route; the refused row becomes `superseded` (final). A repeated
      click returns the same successor and never dispatches twice.
    - an `unknown` send is resent with the SAME id through the engine's resend route (its checks: same session, a complete
      reconciliation that found nothing). Whatever the engine answers short of a 202, the row stays `unknown` ("may have been
      delivered"); an answer final for that id (session_changed, window, …) closes the resend for good (`resend_closed`)."""
    account = _account(call)
    tid = parse_tid(body.tid)
    k = parse_client_msg_id(body.client_msg_id)
    file_ids = _send_files(body, settings)
    check_message(body.message, body.images, len(file_ids))
    digest = body_sha256(tid, body.message, body.images, file_ids)
    _capable(engine_call=True)
    files: list[Any] = []

    def not_allowed(reason: str) -> HTTPException:
        return _no(409, "resend_not_allowed", reason=reason)

    with _db(settings) as conn:
        with _scoped(conn, account):
            _lock(conn, LOCK_SEND, account)
            _expire_reservation(conn, k)
            t, s = _thread_send(conn, account, tid, k, settings, lock=True)
            if s.body_sha256 != digest:
                raise _no(409, "conflict")
            succ = _send(conn.execute(f"SELECT {_SEND_COLS} FROM basht_sends WHERE supersedes = %s", (k,)).fetchone())
            if succ is not None:  # this refused send was already resent: that successor IS the answer (never a second dispatch)
                _expire_reservation(conn, succ.client_msg_id)  # the same stale rule as every other read (round-2 M-i)
                succ = _get_send(conn, succ.client_msg_id) or succ
                return {"send": send_view(succ, tid), "resent": False, "existing": True}
            if s.state not in ("rejected", "unknown"):
                raise not_allowed("state")
            if s.refusal in NEVER_RESEND:
                raise not_allowed("refusal_final")
            if s.resend_closed is not None:
                raise not_allowed("closed")
            if s.attempt >= MAX_ATTEMPTS:  # round-2 M-f: the column's cap, answered as a refusal (never a 503)
                raise not_allowed("attempts")
            if datetime.now(timezone.utc) - s.created_at > RESEND_WINDOW:
                raise not_allowed("window")
            _no_reset_running(conn, account, t)
            if t.archived_at is not None:  # Codex P2 (80bc2ae): an owner-archived conversation refuses a resend as it refuses a send
                raise _no(409, "thread_archived")
            bt = _in_flight(conn, k)
            if bt is not None:
                forget_state(account, tid, bt)
                raise _no(409, "busy", busy_thread=bt)
            if not bc._allow_send(time.monotonic()):  # noqa: SLF001 - Codex P2 (80bc2ae): a resend spends the same shared 20/min
                raise _no(429, "rate_limited")
            if file_ids:
                from . import basht_files as bf
                # a refused send's files were staged again (a NEW send binds them); an unknown one's must still be its own
                files = bf.lock_for_send(conn, file_ids, bound_to=None if s.state == "rejected" else k, image_bytes=_image_bytes(body))
            try:
                with conn.transaction():
                    if s.state == "rejected":
                        k2 = successor(k)
                        conn.execute("UPDATE basht_sends SET state = 'superseded', updated_at = clock_timestamp() WHERE client_msg_id = %s", (k,))
                        # the successor keeps the ORIGINAL message's created_at: a chain never extends the 24 h window (round-2 M-a)
                        r = conn.execute("INSERT INTO basht_sends (account_id, client_msg_id, thread_id, body_sha256, supersedes, created_at, updated_at) "
                                         "VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp()) ON CONFLICT DO NOTHING RETURNING 1",
                                         (account, k2, t.id, digest, k, s.created_at)).fetchone()
                        if r is None:  # round-2 M-b: that id is already another send's (it can only be this K's successor by design)
                            raise not_allowed("successor_taken")
                        if files:
                            bf.bind(conn, files, t.id, k2)
                        attempt = 1
                    else:
                        k2 = None
                        session = s.engine_session_sha256 or _session_before(conn, t, s)
                        attempt = conn.execute("UPDATE basht_sends SET state = 'reserved', attempt = attempt + 1, updated_at = clock_timestamp() "
                                               "WHERE client_msg_id = %s RETURNING attempt", (k,)).fetchone()[0]
            except psycopg.errors.CheckViolation as e:
                # round-2 M-e: the database's own 24 h rule (its clock) refused what the API's clock still allowed: the same answer
                if e.diag.constraint_name == "basht_sends_transition":
                    raise not_allowed("window") from None
                raise
        # COMMITTED: the successor (or this id's new attempt) is reserved before the engine is called
        _hook("after_reserve")
        engine_files = [f.engine_id for f in files]
        if k2 is not None:
            a = engine_json("POST", f"/threads/{tid}/send", _engine_send_body(body, str(k2), engine_files), timeout=SEND_TIMEOUT, deadline=SEND_DEADLINE)
            o = classify_send(a, str(k2), tid)
            forget_state(account, tid, (o.extra or {}).get("busy_thread"))
            s2 = _record_safely(conn, account, k2, o, from_states=("reserved",), attempt=1, files=bool(files))
            if files and o.state == "accepted" and not bf.echo_ok(a.body, files):
                raise _files_not_delivered(conn, account, k2, s2, tid, t.kind)
            _audit("resend", t.kind, status=o.state, refusal=o.refusal, mode="new")
            extra = {x: v for x, v in (o.extra or {}).items() if x in ("busy_thread", "retry_after_ms", "reason", "ack")}
            if files:
                extra["files"] = bf.send_files_view(files)
            if s2 is None:
                return {**_unrecorded(k2, tid, o, extra), "resent": o.state == "accepted"}
            return {"send": send_view(s2, tid, extra), "resent": o.state == "accepted"}
        payload = {**_engine_send_body(body, str(k), engine_files), "originalAt": _ms(s.created_at), "sessionSha256": session.hex() if session else None}
        payload.pop("clientMsgId")
        a = engine_json("POST", f"/threads/{tid}/sends/{k}/resend", payload, timeout=SEND_TIMEOUT, deadline=SEND_DEADLINE)
        forget_state(account, tid, busy_thread(a.body.get("busyThread")) if isinstance(a.body, dict) else None)
        if a.status == 409 and _err(a) == "resend_not_allowed":
            # the engine refused BEFORE sending. It may have been delivered earlier: the row stays unknown (review I-2)
            reason = a.body.get("reason") if isinstance(a.body.get("reason"), str) and a.body["reason"] in RESEND_REASONS else "engine"
            s3 = _record_safely(conn, account, k, Outcome("unknown"), from_states=("reserved",), attempt=attempt,
                                closed=reason if reason in FINAL_RESEND_REASONS else None)
            if reason == "already_received" and s3 is not None:  # review M-9: the engine has it: the read-only reconciliation
                try:
                    if _reconcile(conn, account, tid, s3):
                        with _scoped(conn, account):
                            s3 = _get_send(conn, k) or s3
                        _audit("resend", t.kind, status="already_received")
                        return {"send": send_view(s3, tid, {"reason": "already_received"}), "resent": False}
                except (psycopg.Error, HTTPException) as e:  # nothing was sent; the row stays unknown
                    log.warning("basht thread resend: reconciliation not recorded (%s)", type(e).__name__)
            _audit("resend", t.kind, status="not_allowed", reason=reason)
            raise not_allowed(reason)
        o = classify_send(a, str(k), tid)
        refused = o.refusal
        if o.state == "rejected":
            o = Outcome("unknown", extra=o.extra)  # review I-2: a refusal of the RESEND does not make the original "not sent"
        s4 = _record_safely(conn, account, k, o, from_states=("reserved",), attempt=attempt)
        if files and o.state == "accepted" and not bf.echo_ok(a.body, files):
            raise _files_not_delivered(conn, account, k, s4, tid, t.kind)
    _audit("resend", t.kind, status=o.state, refusal=refused, mode="same")
    extra = {x: v for x, v in (o.extra or {}).items() if x in ("busy_thread", "retry_after_ms", "reason", "ack")}
    extra = {**extra, **({"resend_refusal": refused} if refused else {}), **({"files": bf.send_files_view(files)} if files else {})}
    if s4 is None:
        return {**_unrecorded(k, tid, o, extra), "resent": o.state == "accepted"}
    return {"send": send_view(s4, tid, extra), "resent": o.state == "accepted"}


@router.post("/sends/abandon")
def abandon(body: SendRef, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """«تجاهل»: the owner gives up on an unknown, rejected or interrupted send. Final; nothing is sent."""
    account = _account(call)
    tid = parse_tid(body.tid)
    k = parse_client_msg_id(body.client_msg_id)
    _capable(engine_call=False)
    with _db(settings) as conn, _scoped(conn, account):
        _expire_reservation(conn, k)
        t, s = _thread_send(conn, account, tid, k, settings, lock=True)
        if s.state not in ("unknown", "rejected", "interrupted"):
            raise _no(409, "not_abandonable", state=s.state)
        conn.execute("UPDATE basht_sends SET state = 'abandoned', refusal = NULL, updated_at = now() WHERE client_msg_id = %s", (k,))
        s = _get_send(conn, k) or s
    _audit("abandon", t.kind, status="abandoned")
    return {"send": send_view(s, tid)}


class PendingBody(BaseModel):
    limit: int = Field(100, ge=1, le=200)


@router.post("/sends/pending")
def pending_sends(body: PendingBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """The account's sends whose fate is not settled (reserved, unknown, interrupted) in its OWN VISIBLE conversations, newest first,
    so the app can show their «غير مؤكدة» bubbles again after a reload (review follow-up a). Read-only towards the engine (no
    engine call at all); a stale reservation turns `unknown` first, as on every other read. Never a text: the API keeps none."""
    account = _account(call)
    _capable(engine_call=False)
    with _db(settings) as conn, _scoped(conn, account):
        ensure_legacy(conn, account, settings)
        conn.execute("UPDATE basht_sends SET state = 'unknown', updated_at = now() WHERE state = 'reserved' AND updated_at < now() - %s",
                     (RESERVE_STALE,))
        rows = conn.execute(f"SELECT {', '.join('s.' + c.strip() for c in _SEND_COLS.split(','))}, t.legacy, t.id FROM basht_sends s "
                            "JOIN basht_threads t ON t.account_id = s.account_id AND t.id = s.thread_id "
                            "WHERE s.state IN ('reserved', 'unknown', 'interrupted') AND t.hidden_at IS NULL "
                            "ORDER BY s.created_at DESC, s.client_msg_id LIMIT %s", (body.limit,)).fetchall()
    out = []
    for r in rows:
        s = _send(r[:13])
        out.append(send_view(s, LEGACY_TID if r[13] else r[14].hex))
    _audit("sends_pending", "t", status="ok", count=len(out))
    return {"sends": out}


# ── runs ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _run_send(conn: psycopg.Connection, account: UUID, tid: str, run_id: str, settings: Settings) -> tuple[Thread, Send]:
    """Run ownership: a run is readable only through a basht_sends row of an owned, visible conversation (plan §3.5)."""
    if not CLIENT_MSG_ID_RE.fullmatch(run_id):
        raise _not_found()
    t = find_thread(conn, account, tid, settings)
    if t is None:
        raise _not_found()
    s = _send(conn.execute(f"SELECT {_SEND_COLS} FROM basht_sends WHERE run_id = %s AND thread_id = %s", (run_id, t.id)).fetchone())
    if s is None:
        raise _not_found()
    return t, s


def run_view(j: dict, run_id: str) -> dict[str, Any]:
    """The engine's run view (runOutcome, docs "Run outcome") in a fixed shape. Every flag is explicit."""
    status = j.get("status") if j.get("status") in RUN_STATUSES else "unknown"
    res = j.get("resumed") if isinstance(j.get("resumed"), dict) else None
    resumed = None
    if res and isinstance(res.get("runId"), str) and RESUMED_RUN_RE.fullmatch(res["runId"]):
        resumed = {"run_id": res["runId"], "text": bc._text(res.get("text")), "text_pending": res.get("textPending") is True}  # noqa: SLF001
    code = j.get("errorCode")
    phase = j.get("phase")
    out = {"run_id": run_id, "status": status, "text": bc._text(j.get("text")),  # noqa: SLF001
           "phase": phase if isinstance(phase, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", phase) else None,
           "steps": bm.steps(j.get("steps")), "started_at": bm._ts(j.get("startedAt")), "finished_at": bm._ts(j.get("finishedAt")),  # noqa: SLF001
           "interrupted": j.get("interrupted") is True, "resumed": resumed, "text_pending": j.get("textPending") is True,
           "located": j.get("located") is not False, "truncated": j.get("truncated") is True, "incomplete": j.get("incomplete") is True}
    if status == "error" and isinstance(code, str) and TOKEN_RE.fullmatch(code):
        out["error_code"] = code
    return out


_TERMINAL = {"done": "done", "error": "failed", "stopped": "stopped"}


def _run_session(a: Answer, run_id: str, tid: str) -> bytes | None:
    """The run view's `sessionSha256` (engine follow-up a, additive): 64 lowercase hex, in a 200 answer for exactly this run and
    conversation; anything else (absent, null, malformed, another run's or thread's answer, an older engine): None."""
    j = a.body if a.status == 200 and isinstance(a.body, dict) else {}
    sha = j.get("sessionSha256")
    if j.get("ok") is True and j.get("runId") == run_id and j.get("thread") == tid and isinstance(sha, str) and SHA_RE.fullmatch(sha):
        return bytes.fromhex(sha)
    return None


@router.post("/run")
def run(body: RunRef, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """Live text and status of one run of an owned conversation. Terminal statuses settle the send (done / failed / stopped); a run
    the engine continued after a restart, or an `unknown` one under a different engine boot, is `interrupted` (never re-sent)."""
    account = _account(call)
    tid = parse_tid(body.tid)
    _capable(engine_call=True)
    with _db(settings) as conn:
        with _scoped(conn, account):
            t, s = _run_send(conn, account, tid, body.run_id, settings)
        a = engine_json("GET", f"/threads/{tid}/runs/{body.run_id}")
        if a.status == 404:
            view = run_view({"status": "unknown", "located": False}, body.run_id)
        elif a.status == 200 and isinstance(a.body, dict) and a.body.get("ok") is True:
            view = run_view(a.body, body.run_id)
        else:
            raise _engine_fail(a)
        boot = a.body.get("boot") if isinstance(a.body, dict) else None
        new_state = None
        if view["status"] in _TERMINAL:
            new_state = _TERMINAL[view["status"]]
        elif view["interrupted"] or (view["status"] == "unknown" and isinstance(boot, str) and BOOT_RE.fullmatch(boot) and boot != s.engine_boot):
            new_state = "interrupted" if s.state == "accepted" else None
        session = _run_session(a, body.run_id, tid) if s.engine_session_sha256 is None and s.run_id == body.run_id else None
        if session is not None:
            # B4-sec I-1: the engine session this send's run belongs to, when its 202 carried none (a new conversation's session
            # appears after the ack). Only for a row that has none (never overwritten), and only this send's own run. It names
            # the session holding this turn, so a later lost send of this conversation can be resent with it (_session_before).
            with _scoped(conn, account):
                conn.execute("UPDATE basht_sends SET engine_session_sha256 = %s WHERE client_msg_id = %s AND run_id = %s "
                             "AND engine_session_sha256 IS NULL", (session, s.client_msg_id, body.run_id))
                s = _get_send(conn, s.client_msg_id) or s
        if new_state and new_state != s.state and s.state in ("accepted", "interrupted"):
            with _scoped(conn, account):
                conn.execute("UPDATE basht_sends SET state = %s, updated_at = now() WHERE client_msg_id = %s AND state IN ('accepted', 'interrupted')",
                             (new_state, s.client_msg_id))
                if new_state in ("done", "failed", "stopped"):
                    conn.execute("UPDATE basht_threads SET last_activity_at = GREATEST(last_activity_at, now()) WHERE id = %s", (t.id,))
                s = _get_send(conn, s.client_msg_id) or s
    return {**view, "tid": tid, "state": s.state}


@router.post("/stop")
def stop(body: RunRef, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    account = _account(call)
    tid = parse_tid(body.tid)
    _capable(engine_call=True)
    with _db(settings) as conn, _scoped(conn, account):
        t, _s = _run_send(conn, account, tid, body.run_id, settings)
    a = engine_json("POST", f"/threads/{tid}/runs/{body.run_id}/abort", {})
    if a.status != 200 or not isinstance(a.body, dict):
        raise _engine_fail(a, ("rejected",))
    _audit("stop", t.kind, status="ok")
    return {"aborted": a.body.get("aborted") is True}


# ── reads: history, media, state, search ──────────────────────────────────────────────────────────────────────────────────────
def _owned_read(settings: Settings, call: ServiceCall, tid_raw: str) -> tuple[UUID, str, Thread]:
    account = _account(call)
    tid = parse_tid(tid_raw)
    _capable(engine_call=True)
    with _db(settings) as conn, _scoped(conn, account):
        t = find_thread(conn, account, tid, settings)
    if t is None:
        raise _not_found()
    return account, tid, t


def history_around_supported() -> bool:
    """The engine's (cached) /status advertises history.around.v1. Nothing else: no flag (it is only used when the app asks)."""
    raw, failed, _fresh, _age = bc._engine_status_raw()  # noqa: SLF001
    feats = raw.get("features") if not failed and isinstance(raw, dict) and isinstance(raw.get("features"), list) else []
    return bc.HISTORY_AROUND in feats


@router.post("/history")
def history(body: HistoryBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    account_id, tid, _t = _owned_read(settings, call, body.tid)
    if body.around is not None:
        # B6 (E2): ownership was checked above (another account's tid is a 404 whatever else is in the body)
        if body.before:
            raise _no(400, "bad_request", reason="around_and_before")
        if not MSG_ID_RE.fullmatch(body.around):
            raise _no(400, "bad_request", reason="bad_cursor")
        if not history_around_supported():
            raise _no(409, "not_supported")  # an older engine: the app keeps paging back with `before`
        a = engine_json("GET", f"/threads/{tid}/history?around={body.around}&limit={body.limit}", timeout=30.0)
    else:
        q = f"/threads/{tid}/history?limit={body.limit}" + (f"&before={body.before}" if body.before else "")
        a = engine_json("GET", q, timeout=30.0)
    if a.status == 400 and _err(a) == "bad_request" and a.body.get("reason") == "bad_cursor":
        raise _no(400, "bad_request", reason="bad_cursor")  # review M-9: the owner's cursor, not an outage
    if a.status != 200 or not isinstance(a.body, dict):
        raise _engine_fail(a)
    msgs = a.body.get("messages") if isinstance(a.body.get("messages"), list) else []
    rows = bc.history_rows(msgs, thread=True)
    if settings.files_on:  # B7: doc-<n>.<ext> -> the original name (+ file_id, extract) from basht_files; flag off: never read
        from . import basht_files as bf
        bf.name_history(settings, account_id, rows)
    out = {"tid": tid, "messages": rows, "earlier": bm.cursor(a.body.get("earlier")),
           "found": a.body.get("found") is not False}
    if body.around is not None:
        later = a.body.get("later")
        out["later"] = later if isinstance(later, str) and MSG_ID_RE.fullmatch(later) else None  # a plain message id, never a ledger cursor
    return out


@router.post("/media")
def media(body: MediaBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    _account_id, tid, _t = _owned_read(settings, call, body.tid)
    if not MSG_ID_RE.fullmatch(body.msg) or not bm._REF_RE.fullmatch(body.ref):  # noqa: SLF001
        raise _no(400, "bad_request")
    try:
        raw, ctype, headers = bm._engine("GET", f"/threads/{tid}/media?msg={quote(body.msg, safe='')}&ref={body.ref}",  # noqa: SLF001
                                         timeout=MEDIA_TIMEOUT, max_bytes=bm.MAX_MEDIA_BYTES)
    except bc.EngineError as e:
        raise _no(e.status, e.code) from None
    if ctype not in bm.MEDIA_TYPES:
        raise _no(415, "unsupported")
    return Response(content=raw, media_type=ctype, headers={
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(bm._filename(headers), safe='')}"})  # noqa: SLF001


def _state_row(v: Any) -> dict[str, Any]:
    if not isinstance(v, dict) or v.get("unknown") is True:
        return {"unknown": True}
    if v.get("exists") is False:
        return {"exists": False}
    reason = v.get("archiveReason")
    return {"exists": True, "archived": v.get("archived") is True,
            "archive_reason": reason if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", reason) else None,
            "last_activity_at": bm._ts(v.get("lastActivityAt")), "has_active_run": v.get("hasActiveRun") is True}  # noqa: SLF001


@router.post("/state")
def state(body: StateBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """Engine-side state of the conversations on the visible page (archived by the engine, running, last activity), cached 15 s.
    Only owned, visible tids are asked; last_activity_at moves forward to the engine's (GREATEST, never into the future)."""
    account = _account(call)
    tids = list(dict.fromkeys(parse_tid(x) for x in body.tids))
    _capable(engine_call=True)
    with _db(settings) as conn:
        with _scoped(conn, account):
            owned = {tid: t for tid in tids if (t := find_thread(conn, account, tid, settings)) is not None}
        now = time.monotonic()
        out: dict[str, dict] = {}
        with _state_lock:
            for tid in owned:
                hit = _state_cache.get((account, tid))
                if hit and now - hit[0] < STATE_TTL:
                    # PR #72: how long ago the engine was read for this row (0 = just now), so a caller can tell a cached answer
                    # from one that postdates something it saw (the M-5 follower after a busy refusal)
                    out[tid] = {**hit[1], "age_ms": int((now - hit[0]) * 1000)}
        missing = [tid for tid in owned if tid not in out]
        if missing:
            a = engine_json("GET", f"/threads/state?tids={','.join(missing)}")
            rows = a.body.get("threads") if a.status == 200 and isinstance(a.body, dict) and isinstance(a.body.get("threads"), dict) else {}
            with _scoped(conn, account):
                for tid in missing:
                    v = _state_row(rows.get(tid))
                    out[tid] = v
                    if v.get("last_activity_at"):
                        conn.execute("UPDATE basht_threads SET last_activity_at = GREATEST(last_activity_at, LEAST(to_timestamp(%s / 1000.0), now())) "
                                     "WHERE id = %s", (v["last_activity_at"], owned[tid].id))
            with _state_lock:
                for tid in missing:
                    if not out[tid].get("unknown"):
                        _state_cache[(account, tid)] = (now, out[tid])
                        out[tid] = {**out[tid], "age_ms": 0}
                while len(_state_cache) > 2000:
                    del _state_cache[next(iter(_state_cache))]
    return {"threads": {tid: out[tid] for tid in owned}}


_clock = time.monotonic  # test seam for the search budget


def search_v2_active(settings: Settings) -> bool:
    """B6-1: BASHT_SEARCH_V2 is on AND the engine's (cached) /status advertises search.scope.v2. This is also the `search_v2` capability."""
    if not (settings.basht_threads and settings.basht_search_v2) or not bc.configured():
        return False
    raw, failed, _fresh, _age = bc._engine_status_raw()  # noqa: SLF001
    feats = raw.get("features") if not failed and isinstance(raw, dict) and isinstance(raw.get("features"), list) else []
    return bc.SEARCH_SCOPE_V2 in feats


def _search_row(r: Any, allowed_tids: set[str], sources: set[str]) -> dict[str, Any] | None:
    """One engine result as the app may see it, or None. The source must be one that was asked for, a conversation result must name a
    tid of the exact set sent (a hit outside it is dropped), an owner-side result carries no tid; the snippet is redacted AGAIN here."""
    if not isinstance(r, dict) or r.get("role") not in ("user", "assistant"):
        return None
    if not isinstance(r.get("messageId"), str) or not MSG_ID_RE.fullmatch(r["messageId"]):
        return None
    source = r.get("source", "app")
    if not isinstance(source, str) or source not in sources:
        return None
    tid = r.get("tid")
    if source == "app":
        if tid not in allowed_tids:
            return None
    else:
        tid = None
    snippet = snippet_redact.safe_snippet(r.get("snippet"))
    if snippet is None:
        return None
    return {"source": source, "tid": tid, "message_id": r["messageId"], "role": r["role"], "at": bm._ts(r.get("at")) or 0,  # noqa: SLF001
            "snippet": snippet}


def _in_range(at: int, body: SearchBody) -> bool:
    """The date filters of B6-1, applied here (on the result's own `at`, inclusive), never trusted to the engine."""
    return (body.from_ms is None or at >= body.from_ms) and (body.to_ms is None or at <= body.to_ms)


def _search_v2(q: str, tids: list[str], sources: list[str], body: SearchBody) -> dict[str, Any]:
    """B6-1: the Arabic variants of the query, one engine call each, one after the other, within SEARCH_BUDGET seconds in all: the typed
    query too (each call waits at most min(what is left, SEARCH_CALL_CAP)); a later variant is only started with SEARCH_MIN_CALL left.
    Merged without duplicates on (source, tid, message_id), the typed query's matches first, then newest first. A later variant that
    fails, times out, is rate-limited or runs out of budget leaves what was found, marked truncated; the typed query failing is the
    answer's failure (502, or 429 rate_limited when the engine says so)."""
    started = _clock()
    include = [x for x in sources if x != "app"]
    wanted = set(sources)
    allowed = set(tids)
    found: dict[tuple[str, str | None, str], tuple[int, dict[str, Any]]] = {}
    truncated = indexing = False
    variants = arabic_query.variants(q)
    for n, v in enumerate(variants):
        req: dict[str, Any] = {"q": v, "tids": tids if "app" in wanted else []}
        if include:
            req["include"] = include
        left = SEARCH_BUDGET - (_clock() - started)
        if n > 0 and left < SEARCH_MIN_CALL:
            truncated = True
            break
        wait = min(max(left, SEARCH_MIN_CALL), SEARCH_CALL_CAP)
        a = engine_json("POST", "/threads/search", req, timeout=wait, deadline=wait)
        if a.status != 200 or not isinstance(a.body, dict):
            if n == 0:
                if a.status == 429:
                    raise _no(429, "rate_limited")
                raise _engine_fail(a)
            truncated = True  # a variant that cannot be answered (or the engine's rate limit): keep what the earlier ones found
            break
        truncated = truncated or a.body.get("truncated") is True
        indexing = indexing or a.body.get("indexing") is True
        for r in a.body.get("results") if isinstance(a.body.get("results"), list) else []:
            row = _search_row(r, allowed, wanted)
            if row is None:
                continue
            if not _in_range(row["at"], body):
                continue
            found.setdefault((row["source"], row["tid"], row["message_id"]), (n, row))  # the first (typed query first) keeps the key
    order = {s: i for i, s in enumerate(SEARCH_SOURCES)}
    ranked = sorted(found.values(), key=lambda x: (x[0] > 0, -x[1]["at"], order[x[1]["source"]], x[1]["tid"] or "", x[1]["message_id"]))
    rows = [r for _n, r in ranked]
    return {"results": rows[: body.limit], "truncated": truncated or len(rows) > body.limit, "indexing": indexing, "_variants": len(variants)}


@router.post("/search")
def search(body: SearchBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """Search the owner's visible conversations: the API names the tids (owned, not hidden, newest first, at most 500); the engine
    builds the keys and answers with tids only. A hit outside that set is dropped.

    B6-1, only with search_v2 (BASHT_SEARCH_V2 on and the engine's search.scope.v2): `sources` also reach the main session and the owner's
    direct WhatsApp chat (the engine builds those keys itself; none ever comes from here), the query is tried with its Arabic variants,
    `from_ms`/`to_ms`/`limit` apply, and the answer adds `source` (+ `indexing`) to the old fields. Without it: the B4 behaviour exactly
    (one call, apps only, `sources` other than "app" ignored), still honouring from_ms/to_ms/limit when given."""
    account = _account(call)
    q = arabic_query.clean(body.q)
    if not q or (body.from_ms is not None and body.to_ms is not None and body.from_ms > body.to_ms):
        raise _no(400, "bad_request")
    if body.types is not None:
        return _search_typed(body, q, account, settings, call)
    _capable(engine_call=True)
    v2 = search_v2_active(settings)
    sources = [x for x in SEARCH_SOURCES if x in (body.sources if body.sources else SEARCH_SOURCES) and (v2 or x == "app")]
    with _db(settings) as conn, _scoped(conn, account):  # the owner check applies whichever sources were asked for
        rows: list[Any] = []
        if "app" in sources:
            ensure_legacy(conn, account, settings)
            rows = conn.execute("SELECT id, legacy FROM basht_threads WHERE hidden_at IS NULL ORDER BY last_activity_at DESC, id DESC LIMIT 500").fetchall()
    tids = [LEGACY_TID if legacy else i.hex for i, legacy in rows]
    if not tids and not (set(sources) - {"app"}):
        return {"results": [], "truncated": False, **({"indexing": False} if v2 else {})}
    if v2:
        out = _search_v2(q, tids, sources, body)
        audit_log.record("basht.thread.search", status="ok", results=len(out["results"]), variants=out.pop("_variants"),
                         truncated=out["truncated"])
        return out
    a = engine_json("POST", "/threads/search", {"q": q, "tids": tids}, timeout=SEARCH_TIMEOUT)
    if a.status != 200 or not isinstance(a.body, dict):
        raise _engine_fail(a)
    allowed = set(tids)
    out_rows = []
    for r in a.body.get("results") if isinstance(a.body.get("results"), list) else []:
        if not isinstance(r, dict) or r.get("tid") not in allowed or r.get("role") not in ("user", "assistant"):
            continue
        if not isinstance(r.get("messageId"), str) or not MSG_ID_RE.fullmatch(r["messageId"]):
            continue
        at_ms = bm._ts(r.get("at")) or 0  # noqa: SLF001
        if not _in_range(at_ms, body):
            continue
        out_rows.append({"tid": r["tid"], "message_id": r["messageId"], "role": r["role"], "at": at_ms,
                         "snippet": bc._short(r.get("snippet"), 300) or ""})  # noqa: SLF001
    audit_log.record("basht.thread.search", status="ok", results=len(out_rows))
    return {"results": out_rows[: body.limit], "truncated": a.body.get("truncated") is True or len(out_rows) > body.limit}


def _search_typed(body: SearchBody, q: str, account: UUID, settings: Settings, call: ServiceCall) -> dict[str, Any]:
    """B7: a search with `types`. "messages" is the search above, unchanged, each row marked type "message"; "files" is the name search
    of app/basht_files.py (database only: no engine call at all, so it works whatever the engine supports), rows type "file"
    {file_id, name, kind, tid, at}, after the messages. "files" while BASHT_FILES is off contributes nothing (never an error)."""
    out: dict[str, Any] = {"results": [], "truncated": False}
    if "messages" in body.types:
        out = search(body.model_copy(update={"types": None}), settings, call)
        out = {**out, "results": [{"type": "message", **r} for r in out["results"]]}
    if "files" in body.types and settings.files_on:
        from . import basht_files as bf
        # inside the owner's RLS scope and owner check (_scoped), as every thread route
        rows = bf.search_names(settings, account, q, limit=body.limit + 1, from_ms=body.from_ms, to_ms=body.to_ms)
        out["truncated"] = out["truncated"] or len(rows) > body.limit
        out["results"] = out["results"] + rows[: body.limit]
        audit_log.record("basht.file.search", status="ok", results=min(len(rows), body.limit))
    return out


# ── per-conversation settings, restore, legacy reset ──────────────────────────────────────────────────────────────────────────
_SETTINGS_REFUSALS = ("not_started", "busy", "unknown_model", "model_unavailable", "model_not_selectable", "unsupported_level",
                      "fast_mode_unsupported", "rejected", "bad_request")


def _settings_view(j: dict, tid: str) -> dict[str, Any]:
    m = j.get("model") if isinstance(j.get("model"), dict) else {}
    th = j.get("thinking") if isinstance(j.get("thinking"), dict) else {}
    f = j.get("fast") if isinstance(j.get("fast"), dict) else {}
    mid = m.get("id")
    return {"tid": tid, "started": j.get("started") is True,
            "model": {"id": mid if isinstance(mid, str) and bc._MODEL_RE.fullmatch(mid) else None,  # noqa: SLF001
                      "source": m.get("source") if m.get("source") in ("override", "fallback") else "default"},
            "thinking": {"level": bc._short(th.get("level"), 40), "default": bc._short(th.get("default"), 40), "levels": bc._levels(th.get("levels"))},  # noqa: SLF001
            "fast": {"enabled": f.get("enabled") if isinstance(f.get("enabled"), bool) else None},
            "archived": j.get("archived") is True}


@router.post("/model/get")
def model_get(body: TidBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """A new conversation is `started: false` on the engine's DEFAULT model (nothing is pinned for it)."""
    _a, tid, _t = _owned_read(settings, call, body.tid)
    a = engine_json("GET", f"/threads/{tid}/model")
    if a.status != 200 or not isinstance(a.body, dict):
        raise _engine_fail(a, _SETTINGS_REFUSALS)
    return _settings_view(a.body, tid)


def _setting(settings: Settings, call: ServiceCall, tid_raw: str, what: str, payload: dict, value: str) -> dict:
    _a, tid, t = _owned_read(settings, call, tid_raw)
    a = engine_json("POST", f"/threads/{tid}/{what}", payload, timeout=SETTINGS_TIMEOUT)
    if a.status != 200 or not isinstance(a.body, dict):
        e = _engine_fail(a, _SETTINGS_REFUSALS)
        _audit("setting", t.kind, setting=what, status=e.detail["code"])
        raise e
    _audit("setting", t.kind, setting=what, value=value, status="ok")
    return a.body


@router.post("/model/set")
def model_set(body: ModelSet, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    want = body.model.strip()
    if want != "default" and not bc._MODEL_RE.fullmatch(want):  # noqa: SLF001
        raise _no(400, "bad_request")
    j = _setting(settings, call, body.tid, "model", {"model": want}, want)
    return _settings_view(j, parse_tid(body.tid))


@router.post("/thinking")
def thinking_set(body: ThinkingSet, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    level = body.level.strip()
    if not bc._LEVEL_RE.fullmatch(level):  # noqa: SLF001
        raise _no(400, "bad_request")
    _setting(settings, call, body.tid, "thinking", {"level": level}, level)
    return {"tid": parse_tid(body.tid), "level": None if level == "default" else level}


@router.post("/fast")
def fast_set(body: FastSet, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    _setting(settings, call, body.tid, "fast", {"mode": body.mode}, body.mode)
    return {"tid": parse_tid(body.tid), "mode": body.mode}


@router.post("/restore")
def restore(body: TidBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """Explicit owner action: a conversation the ENGINE archived (after 30 days idle) back to active."""
    _a, tid, t = _owned_read(settings, call, body.tid)
    a = engine_json("POST", f"/threads/{tid}/restore", {}, timeout=SETTINGS_TIMEOUT)
    if a.status == 404 and _err(a) == "not_found":
        return {"tid": tid, "restored": False}
    if a.status != 200 or not isinstance(a.body, dict):
        raise _engine_fail(a, ("rejected",))
    _audit("restore", t.kind, status="ok")
    with _state_lock:
        _state_cache.pop((_a, tid), None)
    return {"tid": tid, "restored": a.body.get("restored") is True}


@router.post("/legacy/reset")
def legacy_reset(settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """The explicit reset of the legacy conversation (replaces legacy /new while threads are on). Refused while a legacy send is
    unresolved (reserved, unknown or interrupted): a reset would make its reconciliation impossible (plan §4.3 rule 4)."""
    account, _tid, t = _owned_read(settings, call, LEGACY_TID)
    # Codex P2 (c404dcb): the check and the engine reset are ONE critical section against legacy reservations, across workers.
    # A session-level advisory lock (not a transaction: no transaction stays open across the engine call) held from before the
    # check until the engine answered (RESET_TIMEOUT at most); its wait is bounded by lock_timeout. Released in `finally`, and by
    # PostgreSQL if this connection dies.
    with _db(settings) as conn:
        conn.execute("SELECT set_config('lock_timeout', %s, false)", (RESET_LOCK_WAIT,))
        try:
            conn.execute("SELECT pg_advisory_lock(%s, hashtext(%s))", (LOCK_LEGACY_RESET, str(account)))
        except psycopg.errors.LockNotAvailable:
            raise _no(409, "busy", busy_thread=LEGACY_TID) from None
        try:
            with _scoped(conn, account):
                n = conn.execute("SELECT count(*) FROM basht_sends WHERE thread_id = %s AND state IN ('reserved', 'unknown', 'interrupted')",
                                 (t.id,)).fetchone()[0]
            if n:
                raise _no(409, "unresolved_sends")
            _hook("reset_locked")
            a = engine_json("POST", "/threads/legacy/reset", {}, timeout=RESET_TIMEOUT)
        finally:
            try:  # round-2 M-h: never mask the reset's own result; closing the connection releases the lock anyway
                conn.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))", (LOCK_LEGACY_RESET, str(account)))
            except psycopg.Error:
                pass
    if a.status != 200 or not isinstance(a.body, dict):
        e = _engine_fail(a, ("rejected",))
        _audit("legacy_reset", "legacy", status=e.detail["code"])
        raise e
    _audit("legacy_reset", "legacy", status="ok")
    return {"at": bm._ts(a.body.get("at")), "earlier": a.body.get("earlier") is True}  # noqa: SLF001


# ── approvals and events (basht_live): the thread an approval belongs to ─────────────────────────────────────────────────────
def thread_ref(v: Any) -> str | None:
    """The engine's `thread` on an approval or event: "legacy", a 32-hex tid, "unknown", or None (not an app conversation)."""
    if v is None:
        return None
    return v if isinstance(v, str) and (v in (LEGACY_TID, "unknown") or TID_RE.fullmatch(v)) else "unknown"


def owner_account(settings: Settings) -> UUID | None:
    """The approved owner account (basht_owner_account(), the auth_ensure_owner rule) for a caller WITHOUT an account of its own:
    only the web notify loop reading the event feed (round-2 review I-A). Owner login must be configured; any failure: None."""
    if not settings.basht_threads or not settings.database_url or not owner_bound(settings):
        return None
    try:
        with _db(settings) as conn:
            r = conn.execute("SELECT basht_owner_account()").fetchone()
        return r[0] if r and isinstance(r[0], UUID) else None
    except HTTPException:
        return None


def note_reply_activity(settings: Settings, account: UUID | None, marks: dict[str, int]) -> None:
    """B6-4 (chain verification): a reply that LANDED (a `chat.final` / `chat.error` the live feed carries for one of the owner's own visible
    conversations) is activity, even when no page is polling that run and nobody asked for the engine's state: `last_activity_at` moves
    forward to the event's own time (GREATEST, never into the future: a replayed old event changes nothing), so `unread` is true on every
    device the moment the feed says so. Only with read state on (flag off: nothing is written). Any failure: nothing; the feed never fails
    because of this. marks: tid ("legacy" or 32 hex) -> the event's time in ms."""
    if not (settings.basht_threads and settings.basht_read_state) or account is None or not marks or not settings.database_url:
        return
    try:
        with _db(settings) as conn, _scoped(conn, account):
            for tid, at in marks.items():
                if not (tid == LEGACY_TID or TID_RE.fullmatch(tid)):
                    continue
                t = find_thread(conn, account, tid, settings)
                if t is not None:
                    conn.execute("UPDATE basht_threads SET last_activity_at = GREATEST(last_activity_at, LEAST(to_timestamp(%s / 1000.0), now())) WHERE id = %s", (at, t.id))
    except HTTPException:
        return


def titles_for(settings: Settings, account: UUID | None, tids: set[str]) -> dict[str, str]:
    """tid -> title for the OWNED, visible ones only. Any failure: {} (the caller shows "unknown conversation")."""
    tids = {t for t in tids if t == LEGACY_TID or TID_RE.fullmatch(t)}
    if account is None or not tids or not settings.database_url:
        return {}
    try:
        with _db(settings) as conn, _scoped(conn, account):
            out = {}
            for tid in tids:
                t = find_thread(conn, account, tid, settings)
                if t is not None:
                    out[tid] = t.title
            return out
    except HTTPException:
        return {}
