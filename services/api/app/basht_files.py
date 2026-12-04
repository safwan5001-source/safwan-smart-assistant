"""BASHT batch 7: documents and the owner's file library, behind the API flag BASHT_FILES (which needs BASHT_THREADS).

    BFF --HMAC (streamed: declared body hash)--> POST /internal/v1/basht/files --(stream)--> engine POST /app/v1/files
                                                   |
                                                   +--> PostgreSQL basht_files (migration 0009, RLS): the ORIGINAL name lives here only

Rules (scratchpad/b7/CONTRACT.md §0, §1, §3; docs/BASHT-B7-API.md):
- OFF unless BASHT_FILES is exactly "on" AND BASHT_THREADS is on. Off, every route here is 404 right after the service signature
  (unsigned = 401 like every /internal route), BEFORE any body or header is validated; nothing reads or writes basht_files.
- The upload is STREAMED: the body is never held in memory. It is counted and hashed as it arrives, its first bytes are checked
  (PDF / ZIP / OLE / UTF-8 text), and it is forwarded chunk by chunk to the engine by a dedicated thread (never one of the 40 threads
  of the request pool). The LAST chunk is held back until the byte count equals Content-Length and the hash equals the signed one, so
  a body that is not what was signed never reaches the engine whole (it discards a short body). At most UPLOAD_SLOTS uploads run at
  once per process (a third one is a fast 429 busy), each within UPLOAD_DEADLINE seconds for its body.
- The engine sees bytes, an idempotency id and an extension hint only: never the original name (it names files doc-<n>.<ext>).
- Every row is read and written inside the owner's RLS transaction (app/basht_threads._scoped): another account's file is 404.
- Audits carry counts, kinds, sizes and states only: never a name, a file id, a tid, a client_msg_id or any content. Nothing here
  logs a name either (log lines carry exception types only).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import threading
import time
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote
from uuid import UUID, uuid5

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from . import arabic_query
from . import basht_chat as bc
from . import basht_threads as bt
from . import service_auth as sa
from .audit import audit_log
from .basht_signing import engine_request
from .config import Settings, get_settings
from .service_auth import ServiceCall

log = logging.getLogger("safwan.basht.files")

# ── limits (CONTRACT §1) ─────────────────────────────────────────────────────────────────────────────────────────────────────────
MAX_FILE_BYTES = 15_000_000           # maxFileBytes: 15,000,000 passes, 15,000,001 is refused
MAX_FILES = 3                         # maxFiles per message
MAX_TOTAL_BYTES = 18_874_368          # maxTotalBytes per message (18 MiB: what fits in one gateway frame)
LOCK_FILES_QUOTA = 7710075            # advisory-lock namespace (pg_advisory_xact_lock(ns, hashtext(account))): 7710071-74 are the threads'
DAILY_BYTES = 200_000_000             # per account, rolling 24 h, every upload counted (a deleted one too)
UPLOAD_SLOTS = 2                      # concurrent uploads per API process (each holds ONE dedicated thread, never a request-pool one)
UPLOAD_DEADLINE = 120.0               # seconds for the whole body to arrive
ENGINE_SOCKET_TIMEOUT = 175.0         # per socket operation towards the engine: its answer comes after its slot wait and extraction
ENGINE_ANSWER_WAIT = 180.0            # the request's wait for the engine once the body is complete (engine worst case: 15 s slot wait
                                      # + 130 s extractor + precheck); the BFF's deadline for this route stays 280 s
UPLOADS_PER_MINUTE = 30               # per process, its own bucket (not the 20/min send budget)
PIPE_POLL = 0.25                      # seconds between the engine thread's checks of the abort flag while it waits for a chunk
QUEUE_CHUNKS = 4                      # chunks buffered between the request and the engine thread (each <= ~64 KiB)
SNIFF_BYTES = 4096                    # the first bytes checked before anything is forwarded
LIST_LIMIT = 50
SEARCH_SCAN = 5000                    # file rows a name search looks at (newest first)
DOWNLOAD_TIMEOUT = 45.0
DELETE_TIMEOUT = 15.0
STAGED_TTL_HOURS = 24
FILES_NS = UUID("62617368-7466-4696-8c65-000000000b07")  # row id = uuid5(FILES_NS, "<account>:<Idempotency-Key>")
BUSY_RETRY_MS = 2000

FILE_FEATURES = ("files.v1", "files.office.v1", "files.ocr.v1")
FILES_V1, FILES_OFFICE, FILES_OCR = FILE_FEATURES

# kind -> (mime, extensions the original name may carry). A closed list: anything else is refused (CONTRACT §1).
KINDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "pdf": ("application/pdf", ("pdf",)),
    "txt": ("text/plain", ("txt", "text", "log")),
    "md": ("text/markdown", ("md", "markdown")),
    "csv": ("text/csv", ("csv",)),
    "json": ("application/json", ("json",)),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ("docx",)),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ("xlsx",)),
    "pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", ("pptx",)),
    "xls": ("application/vnd.ms-excel", ("xls",)),
}
TEXT_KINDS = ("txt", "md", "csv", "json")
OFFICE_KINDS = ("docx", "xlsx", "pptx", "xls")
EXT_HINTS = {ext: kind for kind, (_m, exts) in KINDS.items() for ext in exts}
# The engine's closed refusal list for POST /files (CONTRACT §2.2) -> the status the API answers with.
ENGINE_REFUSALS: dict[str, int] = {"unsupported_type": 415, "empty": 400, "too_large": 413, "macro_rejected": 422, "encrypted": 422,
                                   "corrupt": 422, "unsafe": 422, "busy": 429, "quota": 429, "storage": 507, "rate_limited": 429,
                                   "engine_unavailable": 503}
# Review B7-7: the engine's other DEFINITE refusals of an upload: (status, the API's code, reason). None of them is ever a retryable 502.
ENGINE_DEFINITE: dict[str, tuple[int, str, str | None]] = {
    "conflict": (409, "conflict", None), "idem_reused": (409, "conflict", "idem_reused"),
    "digest_mismatch": (400, "bad_request", "digest_mismatch"), "incomplete": (400, "bad_request", "incomplete"),
    "length_required": (411, "length_required", None)}
EXTRACT_WARNINGS = ("text_truncated", "pages_truncated", "rows_truncated", "sheets_truncated", "scanned_unreadable", "scanned_images_only",
                    "ocr_used", "not_utf8_text", "formulas_uncached", "hidden_content", "external_links_ignored", "dde_neutralised",
                    "transcoded")  # transcoded: non-UTF-8 text (Windows-1256, UTF-16…) converted to UTF-8 for the model; original kept
EXTRACT_COUNTS = ("pages", "pagesRead", "chars", "charsRead", "sheets", "rows", "slides", "sendBytes")
# The bytes a file adds to a chat.send frame: the engine's `sendBytes` (file.sendBytes, else extract.sendBytes, of the upload answer) for
# every kind; only when it is absent: native kinds by size, derived ones (Office, OCR-read PDF) by the bound of the engine's own cap on a
# derived text (lab L10: 60,000 UTF-16 units, at most 3 bytes each in UTF-8, + its truncation line).
DERIVED_MAX_BYTES = 60_000 * 3 + 4096
TEXT_LAYERS = ("full", "partial", "none")

ENGINE_ID_RE = re.compile(r"[0-9a-f]{32}")
FILE_ID_RE = bt.CLIENT_MSG_ID_RE       # our ids: a lowercase UUID, like client_msg_id
SHA_RE = re.compile(r"[0-9a-f]{64}")
DOC_NAME_RE = re.compile(r"doc-([1-3])\.([a-z]{2,4})")
_CURSOR_RE = re.compile(r"[A-Za-z0-9_-]{1,8}")

router = APIRouter(prefix="/internal/v1/basht/files", include_in_schema=False)

_lock = threading.Lock()
_uploads: list[float] = []
_slots = threading.BoundedSemaphore(UPLOAD_SLOTS)
_hooks: dict[str, Any] = {}  # test seams


def reset_limits() -> None:
    global _slots
    with _lock:
        _uploads.clear()
    _slots = threading.BoundedSemaphore(UPLOAD_SLOTS)
    _hooks.clear()


def _no(status: int, code: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, **extra})


def _audit(action: str, **fields: Any) -> None:
    audit_log.record(f"basht.file.{action}", **{k: v for k, v in fields.items() if v is not None})


# ── gates ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def gate_upload(settings: Settings = Depends(get_settings), call: ServiceCall = Depends(sa.require_service_call_stream)) -> ServiceCall:
    """The upload route: the service signature FIRST, then the flag. Off, the call is verified exactly like every other signed
    route (its body read and hashed, 1 MiB at most: BodyLimitMiddleware has the same cap for this path while the flag is off) and
    answered 404 before any header of the upload is looked at. On, the streamed variant: the signed header x-svc-content-sha256
    stands for the body, which the route verifies as it streams."""
    if not settings.files_on:
        raise _no(404, "not_found")
    return call


def gate(settings: Settings = Depends(get_settings), call: ServiceCall = Depends(bt.gate)) -> ServiceCall:
    """Every other /files route: signature, BASHT_THREADS (bt.gate), then BASHT_FILES; a DEPENDENCY, so with the flag off the answer
    is 404 whatever the body is (a 400/422 would tell a caller the route exists)."""
    if not settings.files_on:
        raise _no(404, "not_found")
    return call


def engine_mode() -> str:
    """'on' (the engine advertises files.v1), 'old' (it does not), 'unknown' (status unreadable / no engine). Cached 30 s (bc)."""
    if not bc.configured():
        return "unknown"
    raw, failed, _fresh, _age = bc._engine_status_raw()  # noqa: SLF001
    if failed or not isinstance(raw, dict):
        return "unknown"
    feats = raw.get("features") if isinstance(raw.get("features"), list) else []
    return "on" if FILES_V1 in feats else "old"


def _engine_ready() -> None:
    mode = engine_mode()
    if mode == "old":
        raise _no(404, "files_unavailable")
    if mode == "unknown":
        raise _no(503, "basht_unavailable")


def files_active(settings: Settings) -> bool:
    """The `files_v1` capability: the flag (with BASHT_THREADS) AND the engine advertises files.v1."""
    return settings.files_on and engine_mode() == "on"


def _count(v: Any, cap: int) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= cap else None


def usage_view(engine_files: Any) -> dict[str, Any]:
    """The engine's /status `files` block -> {usage: {count, bytes}, stagedCount} (each optional: absent or malformed = omitted)."""
    out: dict[str, Any] = {}
    if not isinstance(engine_files, dict):
        return out
    u = engine_files.get("usage") if isinstance(engine_files.get("usage"), dict) else None
    if u is not None:
        count, size = _count(u.get("count"), 10_000_000), _count(u.get("bytes"), 10**15)
        if count is not None and size is not None:
            out["usage"] = {"count": count, "bytes": size}
    staged = _count(engine_files.get("stagedCount"), 10_000_000)
    if staged is None and u is not None:
        staged = _count(u.get("stagedCount"), 10_000_000)
    if staged is not None:
        out["stagedCount"] = staged
    return out


def capabilities(settings: Settings, engine_features: Any, engine_attachments: Any,
                 engine_files: Any = None) -> tuple[dict[str, bool], dict[str, Any] | None]:
    """(capabilities, limits) for /engine-status, called ONLY with BASHT_FILES on (off: none of these keys exist). Each capability is
    true only with the flag AND the engine feature; `limits` (None unless files_v1) is the stricter of the API's and the engine's."""
    have = engine_features if isinstance(engine_features, (set, frozenset, list, tuple)) else ()
    v1 = settings.files_on and FILES_V1 in have
    caps = {"files_v1": v1, "files_office": v1 and FILES_OFFICE in have, "files_ocr": v1 and FILES_OCR in have}
    if not v1:
        return caps, None
    eng = engine_attachments.get("files") if isinstance(engine_attachments, dict) and isinstance(engine_attachments.get("files"), dict) else {}

    def stricter(key: str, ours: int) -> int:
        v = eng.get(key)
        return min(ours, v) if isinstance(v, int) and not isinstance(v, bool) and v > 0 else ours

    kinds = [k for k in KINDS if (k not in OFFICE_KINDS or caps["files_office"])]
    if isinstance(eng.get("kinds"), list):
        kinds = [k for k in kinds if k in eng["kinds"]]
    return caps, {"max_files": stricter("maxFiles", MAX_FILES), "max_file_bytes": stricter("maxFileBytes", MAX_FILE_BYTES),
                  "max_total_bytes": stricter("maxTotalBytes", MAX_TOTAL_BYTES), "daily_bytes": DAILY_BYTES, "kinds": kinds,
                  **usage_view(engine_files)}


# ── names ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_RAW_NAME_RE = re.compile(r"[\x20-\x7e]{1,3072}")  # <= 1024 bytes of UTF-8, percent-encoded
_RESERVED = set('<>:"|?*')


def clean_name(raw: str | None) -> str:
    """X-File-Name -> the name kept in the database (and nowhere else). The header is percent-encoded UTF-8 (printable ASCII on the
    wire, at most 3072 characters: up to 1024 bytes of UTF-8); decoded strictly (invalid UTF-8 = refused); NFC; the basename only (no / or \\ survives);
    control, format and bidi-override characters removed (an RLO could disguise «exe.pdf»); reserved characters <>:"|?* become _;
    whitespace runs collapsed; leading/trailing spaces and dots trimmed. At most 255 bytes of UTF-8: a longer name keeps its
    extension and loses the end of its stem. Nothing visible left = refused (400 bad_request / bad_name)."""
    if raw is None or not _RAW_NAME_RE.fullmatch(raw):
        raise _no(400, "bad_request", reason="bad_name")
    try:
        name = unquote(raw, encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _no(400, "bad_request", reason="bad_name") from None
    name = unicodedata.normalize("NFC", name)
    name = re.split(r"[/\\]", name)[-1]
    out = []
    for ch in name:
        cat = unicodedata.category(ch)
        if ch.isspace():
            out.append(" ")
        elif cat in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"):
            continue  # controls, format and bidi characters (an RLO could make «fdp.exe» read as «exe.pdf»), unassigned
        elif not bt.visible_char(ch) and cat not in ("Mn", "Me"):
            continue  # default-ignorable characters (joiners, variation selectors, fillers…); tashkeel (Mn) stays
        else:
            out.append("_" if ch in _RESERVED else ch)
    name = " ".join("".join(out).split()).strip(" .")
    if not name or not any(bt.visible_char(ch) for ch in name):
        raise _no(400, "bad_request", reason="bad_name")
    if len(name.encode("utf-8")) > 255:
        stem, dot, ext = name.rpartition(".")
        if not dot or not stem or len(ext) > 10:
            stem, ext = name, ""
        room = 255 - (len(ext.encode("utf-8")) + 1 if ext else 0)
        stem = stem.encode("utf-8")[:room].decode("utf-8", errors="ignore").rstrip(" .")
        name = f"{stem}.{ext}" if ext else stem
        if not stem:
            raise _no(400, "bad_request", reason="bad_name")
    return name


def ext_of(name: str) -> str | None:
    """The extension hint (lowercase), only from the closed list; never the name itself."""
    _stem, dot, ext = name.rpartition(".")
    ext = ext.lower()
    return ext if dot and ext in EXT_HINTS else None


def download_name(name: str, kind: str) -> str:
    """The name offered on download: the stored one, plus the right extension when its own does not match the kind (a text file
    named «x.exe» is served as «x.exe.txt»)."""
    exts = KINDS.get(kind, ("", ("bin",)))[1]
    return name if (ext_of(name) or "") in exts else f"{name}.{exts[0]}"


def content_disposition(name: str) -> str:
    """attachment; filename="<ASCII fallback>"; filename*=UTF-8''<RFC 5987> (RFC 6266)."""
    ascii_name = "".join(ch if 0x20 <= ord(ch) < 0x7f and ch not in '"\\;%' else "_" for ch in name).strip() or "file"
    if not re.search(r"[A-Za-z0-9]", ascii_name.rpartition(".")[0] or ascii_name):
        ascii_name = "file" + ("." + name.rpartition(".")[2] if "." in name and name.rpartition(".")[2].isascii() else "")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


# ── the first bytes ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
_IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")
_MARKUP = re.compile(rb"\s*(?:<!doctype\s+html|<html|<svg|<\?xml|<script)", re.I)


def sniff(first: bytes, ext: str | None, complete: bool) -> str:
    """The class of the first bytes: 'pdf' | 'zip' | 'ole' | 'text', or a refusal (415 unsupported_type with a reason; the engine
    decides the exact kind from the whole body). `complete`: `first` is the whole body (a short file)."""
    def refuse(reason: str) -> HTTPException:
        return _no(415, "unsupported_type", reason=reason)
    if first.startswith(b"%PDF-"):
        return "pdf"
    if first.startswith(b"PK\x03\x04"):
        if ext not in ("docx", "xlsx", "pptx"):
            raise refuse("archive")  # zip and other archives: never (Office files must be named as such)
        return "zip"
    if first.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        if ext != "xls":
            raise refuse("legacy_office")  # .doc / .ppt and anything else in an OLE container: never
        return "ole"
    if first.startswith(_IMAGE_MAGIC) or (first[:4] == b"RIFF" and first[8:12] == b"WEBP"):
        raise refuse("image")  # photos keep the image path
    # A file NAMED as text (txt/md/csv/json…) may be in another encoding: the engine transcodes Windows-1256 / UTF-16 text to UTF-8
    # (Extract warning `transcoded`, original kept). Such a file passes here as UTF-16 with a BOM, or as 8-bit text without NUL bytes;
    # the engine decides whether it is text. Anything not named as text must be UTF-8.
    named_text = ext is not None and EXT_HINTS.get(ext) in TEXT_KINDS
    if first.startswith((b"\xff\xfe", b"\xfe\xff")):
        if not named_text:
            raise refuse("binary")
        probe = first[2:].decode("utf-16-le" if first.startswith(b"\xff\xfe") else "utf-16-be", errors="ignore").encode()
    else:
        if b"\x00" in first:
            raise refuse("binary")
        probe = first[3:] if first.startswith(b"\xef\xbb\xbf") else first
        try:
            probe.decode("utf-8")
        except UnicodeDecodeError as e:
            # a multi-byte character cut at the end of the window is not an error (unless the body ends there)
            if not named_text and (complete or e.start < len(probe) - 3 or e.reason != "unexpected end of data"):
                raise refuse("binary") from None
    if _MARKUP.match(probe):
        raise refuse("markup")  # html, svg, xml: never
    if ext in OFFICE_KINDS or ext == "pdf":
        raise refuse("mismatch")  # named as a document, but its bytes are text
    return "text"


# ── rows ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
_COLS = ("f.id, f.engine_id, f.thread_id, f.client_msg_id, f.n, f.direction, f.name, f.kind, f.mime, f.size, f.sha256, f.state, f.extract, "
         "f.created_at, f.expires_at, f.deleted_at")


@dataclass(frozen=True)
class FileRow:
    id: UUID
    engine_id: str
    thread_id: UUID | None
    client_msg_id: UUID | None
    n: int | None
    direction: str
    name: str
    kind: str
    mime: str
    size: int
    sha256: str
    state: str
    extract: dict | None
    created_at: datetime
    expires_at: datetime | None
    deleted_at: datetime | None

    def available(self, now: datetime) -> bool:
        if self.state == "sent":
            return True
        return self.state == "staged" and (self.expires_at is None or self.expires_at > now)


def _file(r: Any) -> FileRow | None:
    return FileRow(*r[:16]) if r else None


def _ms(v: datetime | None) -> int | None:
    return int(v.timestamp() * 1000) if v is not None else None


def file_view(f: FileRow, now: datetime, tid: str | None = None) -> dict[str, Any]:
    return {"id": str(f.id), "name": f.name, "kind": f.kind, "mime": f.mime, "size": f.size, "direction": f.direction, "state": f.state,
            "thread": tid, "createdAt": _ms(f.created_at), "expiresAt": _ms(f.expires_at) if f.state == "staged" else None,
            "available": f.available(now), "extract": f.extract}


def clean_extract(v: Any) -> dict[str, Any] | None:
    """The engine's Extract (CONTRACT §2.3) in its closed shape: unknown keys, unknown warning codes and out-of-range numbers are
    dropped (never repaired); text never passes. None for anything that is not an object."""
    if not isinstance(v, dict):
        return None
    out: dict[str, Any] = {"kind": v["kind"] if v.get("kind") in KINDS else None, "truncated": v.get("truncated") is True,
                           "warnings": list(dict.fromkeys(w for w in (v.get("warnings") if isinstance(v.get("warnings"), list) else [])
                                                         if w in EXTRACT_WARNINGS))}
    for k in EXTRACT_COUNTS:
        x = v.get(k)
        if isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 1_000_000_000:
            out[k] = x
    if v.get("textLayer") in TEXT_LAYERS:
        out["textLayer"] = v["textLayer"]
    nc = v.get("nextCursor")
    if isinstance(nc, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", nc):
        out["nextCursor"] = nc
    # never a silent cut (CONTRACT §0): a truncated extract without any *_truncated warning gets the generic one
    if out["truncated"] and not any(w.endswith("_truncated") for w in out["warnings"]):
        out["warnings"].append("text_truncated")
    return out


# ── per-process limits ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _allow_upload(now: float) -> bool:
    with _lock:
        _uploads[:] = [t for t in _uploads if now - t < 60]
        if len(_uploads) >= UPLOADS_PER_MINUTE:
            return False
        _uploads.append(now)
        return True


# ── the upload ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
class _Abort(Exception):
    """Raised INSIDE the body iterator: the engine connection is dropped mid-body, so the engine never commits the upload."""


_END = object()


@dataclass
class _Pipe:
    """The request (event loop) -> engine thread hand-over: a small asyncio queue (backpressure without blocking the loop or using a
    request-pool thread), an abort flag the thread polls, and the thread's result as a future of the loop."""
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue
    aborted: threading.Event
    done: asyncio.Future
    deadline: float

    def chunks(self) -> Iterator[bytes]:
        held: bytes | None = None
        while True:
            # ONE pending get per item, never cancelled while waiting (review B7-2: cancelling a get that had just completed at the
            # poll timeout dropped that chunk). Between polls the abort flag and the deadline are checked; on abort the get is
            # cancelled, and a chunk it may still take is irrelevant: the body is abandoned anyway.
            if self.aborted.is_set():
                raise _Abort()  # never start a get for an abandoned body (its loop may already be gone)
            fut = asyncio.run_coroutine_threadsafe(self.queue.get(), self.loop)
            while True:
                if self.aborted.is_set() or time.monotonic() > self.deadline:
                    fut.cancel()
                    raise _Abort()
                try:
                    item = fut.result(timeout=PIPE_POLL)
                    break
                except TimeoutError:
                    continue
                except Exception:  # noqa: BLE001 - the loop is gone (shutdown), or the get was cancelled: never complete the body
                    raise _Abort() from None
            if item is _END:
                break
            if held is not None:
                yield held
            held = item
        if self.aborted.is_set():
            raise _Abort()
        if held is not None:
            yield held  # the LAST chunk: only once the request side verified count and hash (it sent _END)

    async def put(self, item: Any) -> bool:
        """Hand one item over; False when the engine thread already finished (it answered, or failed)."""
        if self.done.done():
            return False
        put = asyncio.ensure_future(self.queue.put(item))
        await asyncio.wait({put, self.done}, return_when=asyncio.FIRST_COMPLETED)
        if not put.done():
            put.cancel()
            return False
        return True


def _engine_upload(body: Iterator[bytes], path: str, size: int, sha: str) -> bt.Answer:
    """ONE streamed POST to the engine (in the dedicated upload thread). Never retried, never redirected (bc.urlopen)."""
    cfg = bc._config()  # noqa: SLF001
    if cfg is None:
        return bt.Answer(None, None)
    base, token = cfg
    req = engine_request(base, path, method="POST", data=body, content_sha256=sha,
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "basht-app/1",
                                  "Content-Type": "application/octet-stream", "Content-Length": str(size)})
    try:
        with bc.urlopen(req, timeout=ENGINE_SOCKET_TIMEOUT) as res:
            raw = res.read(64 * 1024 + 1)
            status = getattr(res, "status", None) or 200
    except HTTPError as e:
        try:
            raw = e.read(64 * 1024)
        except Exception:  # noqa: BLE001
            raw = b""
        status = e.code
    except _Abort:
        return bt.Answer(None, {"aborted": True})
    except (URLError, TimeoutError, OSError, ValueError) as e:
        return bt.Answer(None, None, refused=bt._connect_refused(e))  # noqa: SLF001
    try:
        j = json.loads(raw) if raw and len(raw) <= 64 * 1024 else None
    except ValueError:
        j = None
    return bt.Answer(status, j)


def _refusal(a: bt.Answer) -> HTTPException:
    """A non-201 engine answer as the API's closed list (never engine text)."""
    if a.status is None:
        return _no(502, "basht_unavailable")
    code = bt._err(a)  # noqa: SLF001
    if a.status == 404:
        bt._forget_status()  # noqa: SLF001 - an engine rolled back to one without /files: re-read its capabilities
        return _no(404, "files_unavailable")
    if code in ENGINE_DEFINITE:
        st, api_code, reason = ENGINE_DEFINITE[code]
        return _no(st, api_code, **({"reason": reason} if reason else {}))
    if code in ENGINE_REFUSALS:
        extra: dict[str, Any] = {}
        j = a.body if isinstance(a.body, dict) else {}
        ra = j.get("retryAfterMs")
        if isinstance(ra, int) and not isinstance(ra, bool) and 0 < ra <= 600_000:
            extra["retry_after_ms"] = ra
        elif isinstance(j.get("retryAfter"), int) and not isinstance(j.get("retryAfter"), bool) and 0 < j["retryAfter"] <= 600:
            extra["retry_after_ms"] = j["retryAfter"] * 1000  # seconds, the HTTP convention
        return _no(ENGINE_REFUSALS[code], code, **extra)
    return _no(502, "basht_unavailable")


def _accepted(a: bt.Answer, size: int, sha: str) -> tuple[dict, dict | None] | None:
    """A well-formed 201 for exactly these bytes: (file, extract), else None."""
    j = a.body if isinstance(a.body, dict) else {}
    f = j.get("file") if isinstance(j.get("file"), dict) else None
    if a.status not in (200, 201) or j.get("ok") is not True or f is None:
        return None
    if not (isinstance(f.get("id"), str) and ENGINE_ID_RE.fullmatch(f["id"]) and f.get("kind") in KINDS
            and f.get("mime") == KINDS[f["kind"]][0] and f.get("size") == size and f.get("sha256") == sha):
        return None
    exp = f.get("expiresAt")
    f = {**f, "expiresAt": exp if isinstance(exp, int) and not isinstance(exp, bool) and 0 < exp < 10**14 else None}
    extract = clean_extract(j.get("extract"))
    sb = f.get("sendBytes")
    if isinstance(sb, int) and not isinstance(sb, bool) and 0 <= sb <= 1_000_000_000:
        extract = {**(extract or {"kind": f["kind"], "truncated": False, "warnings": []}), "sendBytes": sb}
    return f, extract


def _pre_upload(settings: Settings, account: UUID, row_id: UUID, size: int) -> FileRow | None:
    """Before one byte is read: this Idempotency-Key's row (a retry), or the day's quota."""
    with bt._db(settings) as conn, bt._scoped(conn, account):  # noqa: SLF001
        f = _file(conn.execute(f"SELECT {_COLS} FROM basht_files f WHERE f.id = %s", (row_id,)).fetchone())
        if f is not None:
            return f
        used = conn.execute("SELECT COALESCE(sum(size), 0) FROM basht_files WHERE direction = 'in' AND created_at > now() - interval '24 hours'"
                            ).fetchone()[0]
    if int(used) + size > DAILY_BYTES:
        raise _no(429, "quota", limit=DAILY_BYTES)
    return None


def _record_upload(settings: Settings, account: UUID, row_id: UUID, name: str, f: dict, extract: dict | None) -> tuple[FileRow, bool]:
    """The row of an upload the engine accepted -> (row, created). A concurrent retry of the same key (or an engine id this account
    already has) returns that row."""
    with bt._db(settings) as conn, bt._scoped(conn, account):  # noqa: SLF001
        # The daily budget is checked again HERE, under a per-account lock, in the transaction that records the bytes: two uploads that both
        # passed the pre-check (the slots allow two at once) cannot together exceed it (Codex P2). A retry of a row that exists adds no bytes.
        bt._lock(conn, LOCK_FILES_QUOTA, account)  # noqa: SLF001
        if conn.execute("SELECT 1 FROM basht_files f WHERE f.id = %s", (row_id,)).fetchone() is None:
            used = conn.execute("SELECT COALESCE(sum(size), 0) FROM basht_files WHERE direction = 'in' AND created_at > now() - interval '24 hours'"
                                ).fetchone()[0]
            if int(used) + int(f["size"]) > DAILY_BYTES:
                raise _no(429, "quota", limit=DAILY_BYTES)
        r = conn.execute(
            "INSERT INTO basht_files AS f (id, account_id, engine_id, direction, name, kind, mime, size, sha256, state, extract, expires_at) "
            "VALUES (%s, %s, %s, 'in', %s, %s, %s, %s, %s, 'staged', %s, "
            " COALESCE(to_timestamp(%s::double precision / 1000.0), now() + make_interval(hours => %s))) "
            f"ON CONFLICT DO NOTHING RETURNING {_COLS}",
            (row_id, account, f["id"], name, f["kind"], f["mime"], f["size"], f["sha256"],
             json.dumps(extract) if extract is not None else None, f["expiresAt"], STAGED_TTL_HOURS)).fetchone()
        if r is not None:
            return _file(r), True
        got = _file(conn.execute(f"SELECT {_COLS} FROM basht_files f WHERE f.id = %s OR f.engine_id = %s ORDER BY f.id = %s DESC LIMIT 1",
                                 (row_id, f["id"], row_id)).fetchone())
    if got is None:
        raise _no(409, "conflict")
    return got, False


def _existing(f: FileRow, sha: str, now: datetime) -> dict[str, Any]:
    if f.sha256 != sha or f.direction != "in":
        raise _no(409, "conflict")
    if f.state == "deleted":
        raise _no(409, "conflict", reason="deleted")
    return {**file_view(f, now), "existing": True}


def _now() -> datetime:
    from datetime import timezone
    return datetime.now(timezone.utc)


@router.post("")
async def upload(request: Request, call: ServiceCall = Depends(gate_upload)):
    """POST /internal/v1/basht/files — a raw body (the file's bytes), streamed to the engine. Headers: Content-Length (required),
    x-svc-content-sha256 (signed: sha256 of the body), Idempotency-Key (a lowercase UUID, stable across retries of ONE file),
    X-File-Name (percent-encoded UTF-8). 201 {id, name, kind, mime, size, state, extract, expiresAt, …}; a retry of the same key and
    bytes: 200 with the same row (`existing: true`), without reading the body or calling the engine."""
    account = bt._account(call)  # noqa: SLF001
    settings = get_settings()
    h = request.headers
    te = h.get("transfer-encoding")
    cl = h.getlist("content-length")
    if te is not None and cl:
        raise _no(400, "bad_request", reason="ambiguous_length")
    if len(cl) != 1 or not sa._CL_RE.fullmatch(cl[0]):  # noqa: SLF001
        raise _no(411, "length_required")
    size = int(cl[0])
    if size == 0:
        raise _no(400, "empty")
    if size > MAX_FILE_BYTES:
        raise _no(413, "too_large", reason="file_too_large", limit=MAX_FILE_BYTES)
    key = h.get("idempotency-key")
    if len(h.getlist("idempotency-key")) != 1 or not isinstance(key, str) or not FILE_ID_RE.fullmatch(key):
        raise _no(400, "bad_request", reason="bad_idempotency_key")
    if len(h.getlist("x-file-name")) != 1:
        raise _no(400, "bad_request", reason="bad_name")
    name = clean_name(h.get("x-file-name"))
    ext = ext_of(name)
    sha = h[sa.H_CONTENT_SHA]
    await run_in_threadpool(_engine_ready)
    row_id = uuid5(FILES_NS, f"{account}:{key}")
    existing = await run_in_threadpool(_pre_upload, settings, account, row_id, size)
    if existing is not None:
        _audit("upload", status="existing", kind=existing.kind, bytes=existing.size)
        return JSONResponse(_existing(existing, sha, _now()), status_code=200)
    if not _allow_upload(time.monotonic()):
        _audit("upload", status="rate_limited")
        raise _no(429, "rate_limited")
    if not _slots.acquire(blocking=False):
        _audit("upload", status="busy")
        raise _no(429, "busy", retry_after_ms=BUSY_RETRY_MS)
    started = time.monotonic()
    state = {"thread": False}
    try:
        path = f"/files?idem={row_id}" + (f"&ext={ext}" if ext else "")
        answer = await _stream(request, size, sha, ext, path, state)
    finally:
        if not state["thread"]:
            _slots.release()  # otherwise the engine thread releases its slot when it really ends (a bound on threads, not requests)
    ms = int((time.monotonic() - started) * 1000)
    got = _accepted(answer, size, sha)
    if got is None:
        e = _refusal(answer) if not (answer.status in (200, 201)) else _no(502, "basht_unavailable")
        if answer.status in (200, 201):
            await run_in_threadpool(_engine_delete_quiet, answer)  # an answer that does not describe these bytes: never kept
        _audit("upload", status=e.detail["code"], bytes=size, ms=ms)
        raise e
    f, extract = got
    try:
        row, created = await run_in_threadpool(_record_upload, settings, account, row_id, name, f, extract)
    except HTTPException:
        await run_in_threadpool(_engine_delete_quiet, answer)  # not recorded: never leave an engine file nobody can see
        _audit("upload", status="unrecorded", kind=f["kind"], bytes=size, ms=ms)
        raise
    _audit("upload", status="ok" if created else "existing", kind=row.kind, bytes=row.size, ms=ms,
           warnings=len((extract or {}).get("warnings", [])))
    if not created:  # a concurrent retry of this key won the insert (or the engine named a file this account already has)
        if row.engine_id != f["id"]:
            # review B7-6: this upload's own engine file is not the row's: nobody would ever see or delete it
            await run_in_threadpool(_engine_delete_quiet, answer)
        return JSONResponse(_existing(row, sha, _now()), status_code=200)
    return JSONResponse(file_view(row, _now()), status_code=201)


def _engine_delete_quiet(a: bt.Answer) -> None:
    f = a.body.get("file") if isinstance(a.body, dict) and isinstance(a.body.get("file"), dict) else {}
    if isinstance(f.get("id"), str) and ENGINE_ID_RE.fullmatch(f["id"]):
        bt.engine_json("DELETE", f"/files/{f['id']}", timeout=DELETE_TIMEOUT)


async def _stream(request: Request, size: int, sha: str, ext: str | None, path: str, state: dict) -> bt.Answer:
    """Read the body (count, hash, first-bytes check) and forward it to the engine thread (state["thread"] = it was started: it then
    owns the upload slot and releases it when it ends). -> the engine's answer. Raises the API's refusal for a body that is not what was declared/signed (the engine connection is then dropped mid-body)."""
    loop = asyncio.get_running_loop()
    pipe = _Pipe(loop, asyncio.Queue(maxsize=QUEUE_CHUNKS), threading.Event(), loop.create_future(),
                 time.monotonic() + UPLOAD_DEADLINE + 10)
    hasher = hashlib.sha256()
    count = 0
    pending: list[bytes] = []   # only until the first bytes are checked (<= SNIFF_BYTES + one chunk)
    started = False
    finished = False

    def run() -> None:
        ans: bt.Answer | None = None
        try:
            hook = _hooks.get("engine_thread")
            if hook:
                hook()
            ans = _engine_upload(pipe.chunks(), path, size, sha)
        except BaseException as e:  # noqa: BLE001 - never die silently: the request must get an answer
            log.warning("basht file upload thread failed (%s)", type(e).__name__)
            ans = bt.Answer(None, None)
        finally:
            _slots.release()

            def settle(a: bt.Answer | None = ans) -> None:
                if not pipe.done.done():
                    pipe.done.set_result(a)
            try:
                loop.call_soon_threadsafe(settle)
            except RuntimeError:  # the loop is closed: nobody is waiting any more
                pass

    def start() -> None:
        nonlocal started
        threading.Thread(target=run, name="basht-file-upload", daemon=True).start()
        started = state["thread"] = True

    try:
        async with asyncio.timeout(UPLOAD_DEADLINE):
            async for chunk in request.stream():
                if not chunk:
                    continue
                count += len(chunk)
                if count > size:
                    raise _no(400, "bad_request", reason="length_mismatch")
                hasher.update(chunk)
                if not started:
                    pending.append(chunk)
                    head = b"".join(pending)
                    if len(head) < SNIFF_BYTES and count < size:
                        continue
                    sniff(head[:SNIFF_BYTES], ext, complete=count == size and len(head) <= SNIFF_BYTES)
                    start()
                    for c in pending:
                        if not await pipe.put(c):
                            break
                    pending.clear()
                    continue
                if not await pipe.put(chunk):
                    break  # the engine thread already finished (it answered or failed): stop reading
            else:
                if count != size:
                    raise _no(400, "bad_request", reason="length_mismatch")
                if hasher.hexdigest() != sha:
                    log.warning("basht file upload: body does not match its signed hash")
                    raise _no(400, "bad_request", reason="digest_mismatch")
                finished = True
                await pipe.put(_END)
        if not started:  # cannot happen for size > 0 (the body ended inside the window), kept as a guard
            raise _no(400, "bad_request", reason="length_mismatch")
        try:
            async with asyncio.timeout(ENGINE_ANSWER_WAIT):
                answer = await asyncio.shield(pipe.done)
        except TimeoutError:
            pipe.aborted.set()
            return bt.Answer(None, None)
        return answer
    except TimeoutError:
        pipe.aborted.set()
        _audit("upload", status="request_timeout", bytes=count)
        raise _no(408, "request_timeout") from None
    except ClientDisconnect:
        pipe.aborted.set()
        _audit("upload", status="client_gone", bytes=count)
        raise _no(400, "bad_request", reason="incomplete") from None
    except BaseException:
        pipe.aborted.set()
        raise
    finally:
        if not finished:
            pipe.aborted.set()


# ── sends with files (called by app/basht_threads.py inside its reservation transaction) ───────────────────────────────────────
def parse_ids(v: Any) -> list[UUID]:
    """`files` of a send: <= 3 distinct lowercase UUIDs, in the order the owner attached them (= n 1..3)."""
    if not isinstance(v, list):
        raise _no(400, "bad_request", reason="bad_file_id")
    if len(v) > MAX_FILES:
        raise _no(400, "bad_request", reason="too_many_files")
    out = []
    for x in v:
        if not isinstance(x, str) or not FILE_ID_RE.fullmatch(x):
            raise _no(400, "bad_request", reason="bad_file_id")
        out.append(UUID(x))
    if len(set(out)) != len(out):
        raise _no(400, "bad_request", reason="duplicate_file")
    return out


def send_bytes(f: FileRow) -> int:
    """What this file adds to the chat.send frame: the engine's `file.sendBytes` WHENEVER the upload answer carried it, for every kind
    (native: its size, or its UTF-8 copy's when `transcoded`; Office / OCR-read PDF: the derived doc-<n>.md after the engine's cut). It is
    kept with the row (extract.sendBytes, written once at upload; never re-read from the engine at send time). Absent (an older engine):
    native kinds by their size, derived ones by the engine's derived-text cap."""
    ex = f.extract if isinstance(f.extract, dict) else {}
    sb = ex.get("sendBytes")
    if isinstance(sb, int) and not isinstance(sb, bool) and sb >= 0:
        return sb
    derived = f.kind in OFFICE_KINDS or "ocr_used" in (ex.get("warnings") or [])
    if not derived:
        return f.size
    return min(f.size, DERIVED_MAX_BYTES)


def lock_for_send(conn: psycopg.Connection, ids: list[UUID], *, bound_to: UUID | None = None, image_bytes: int = 0) -> list[FileRow]:
    """Inside the send's reservation transaction (RLS): lock the files and check them, in the given order. A refusal here rolls the
    reservation back (no row). `bound_to` (a same-id resend of an unknown send): the files must still be this send's own.
      404 file_not_found          not this account's (or no such id): the same answer either way
      409 file_unavailable {reason: deleted | sent | expired | failed | other_send}
      413 too_large {reason: files_too_large}   what the files add to the frame (send_bytes: derived texts count, not originals)
                                                plus the message's photos (`image_bytes`) exceed maxTotalBytes"""
    rows = {f.id: f for f in (_file(r) for r in conn.execute(
        f"SELECT {_COLS} FROM basht_files f WHERE f.id = ANY(%s) AND f.direction = 'in' ORDER BY f.id FOR UPDATE", (ids,)).fetchall())}
    now = conn.execute("SELECT now()").fetchone()[0]
    out = []
    for i in ids:
        f = rows.get(i)
        if f is None:
            raise _no(404, "file_not_found")
        if f.state in ("deleted", "failed"):
            raise _no(409, "file_unavailable", reason=f.state)
        if bound_to is not None:
            if f.state != "sent" or f.client_msg_id != bound_to:
                raise _no(409, "file_unavailable", reason="other_send")
        elif f.state == "sent":
            raise _no(409, "file_unavailable", reason="sent")
        elif f.expires_at is not None and f.expires_at <= now:
            raise _no(409, "file_unavailable", reason="expired")
        out.append(f)
    if sum(send_bytes(f) for f in out) + image_bytes > MAX_TOTAL_BYTES:
        raise _no(413, "too_large", reason="files_too_large", limit=MAX_TOTAL_BYTES)
    return out


def bind(conn: psycopg.Connection, files: list[FileRow], thread_id: UUID, k: UUID) -> None:
    """The files become this send's (n = 1..3 in order) and `sent`. After the send row exists (the FK on client_msg_id)."""
    for n, f in enumerate(files, start=1):
        conn.execute("UPDATE basht_files SET state = 'sent', thread_id = %s, client_msg_id = %s, n = %s WHERE id = %s",
                     (thread_id, k, n, f.id))


def release_rejected(conn: psycopg.Connection, k: UUID) -> None:
    """A DEFINITE refusal of send K (nothing reached the gateway): its files are staged again (sendable; the binding stays as a record
    until they are bound to another send)."""
    conn.execute("UPDATE basht_files SET state = 'staged' WHERE client_msg_id = %s AND state = 'sent'", (k,))


def echo_ok(body: Any, files: list[FileRow]) -> bool:
    """Review B7-4: the engine's 202 must echo exactly the files it put on the turn: [{id: <engine id>, n}] in order. Anything else
    (absent: an engine that dropped them; another list) = the files were NOT delivered."""
    echo = body.get("files") if isinstance(body, dict) else None
    if not isinstance(echo, list) or len(echo) != len(files):
        return False
    return all(isinstance(e, dict) and e.get("id") == f.engine_id and e.get("n") == n for n, (e, f) in enumerate(zip(echo, files), start=1))


def fresh_engine_files() -> bool:
    """Review B7-4: before a send that carries files, the engine's /status read NOW (never the 30 s cache): files.v1 advertised?
    An unreadable status is 503 (nothing reserved)."""
    try:
        raw = bc._call("GET", "/status", timeout=bc.VOICE_STATUS_TIMEOUT)  # noqa: SLF001
    except bc.EngineError:
        raise _no(503, "basht_unavailable") from None
    feats = raw.get("features") if isinstance(raw, dict) and isinstance(raw.get("features"), list) else []
    return FILES_V1 in feats


def send_files_view(files: list[FileRow]) -> list[dict[str, Any]]:
    return [{"id": str(f.id), "n": n, "name": f.name, "kind": f.kind, "size": f.size} for n, f in enumerate(files, start=1)]


# ── history: doc-n.ext -> the original name ────────────────────────────────────────────────────────────────────────────────────────
def name_history(settings: Settings, account: UUID, rows: list[dict]) -> None:
    """In place: every owner row whose run (= its client_msg_id) carried files gets, for each `doc-<n>.<ext>` file of its media, the
    ORIGINAL name, `file_id`, `extract` and `available` from basht_files (never from the engine). One query per page. Rows of
    another account's send never match (RLS). Any database failure leaves the engine's names (never an error for history)."""
    want: dict[UUID, list[tuple[dict, int]]] = {}
    for r in rows:
        k = r.get("runId") if r.get("role") == "user" else None
        if not isinstance(k, str) or not bt.CLIENT_MSG_ID_RE.fullmatch(k):
            continue
        for m in r.get("media") or []:
            mm = DOC_NAME_RE.fullmatch(m.get("name") or "") if isinstance(m, dict) and m.get("kind") == "file" else None
            if mm:
                want.setdefault(UUID(k), []).append((m, int(mm.group(1))))
    if not want:
        return
    try:
        with bt._db(settings) as conn, bt._scoped(conn, account):  # noqa: SLF001
            found = [_file(r) for r in conn.execute(f"SELECT {_COLS} FROM basht_files f WHERE f.client_msg_id = ANY(%s) AND f.direction = 'in'",
                                                    (list(want),)).fetchall()]
    except HTTPException:
        return
    by = {(f.client_msg_id, f.n): f for f in found if f is not None}
    for k, items in want.items():
        for m, n in items:
            f = by.get((k, n))
            if f is None:
                continue
            m["name"] = f.name[:255]
            m["file_id"] = str(f.id)
            m["extract"] = f.extract
            if f.state == "deleted":
                m["available"] = False


# ── search by name (no engine needed) ────────────────────────────────────────────────────────────────────────────────────────────
_MARKS_SQL = "[ً-ٰٟـ]"
NAME_NORM_SQL = f"lower(translate(regexp_replace(f.name, '{_MARKS_SQL}', '', 'g'), 'أإآٱى', 'ااااي'))"
_ALEF = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي"})


def norm_name(text: str) -> str:
    """The same folding as NAME_NORM_SQL: tashkeel/tatweel out, every alef form -> ا, ى -> ي (no stopword exception: a name is not a
    sentence), lowercase, whitespace collapsed."""
    return " ".join(re.sub(_MARKS_SQL, "", text).translate(_ALEF).lower().split())


def name_patterns(q: str) -> list[str]:
    """ILIKE patterns for the Arabic variants of the query (app/arabic_query.py), folded like the names; % _ \\ escaped."""
    out: list[str] = []
    for v in arabic_query.variants(q):
        n = norm_name(v)
        if n:
            p = "%" + n.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            if p not in out:
                out.append(p)
    return out


def search_names(settings: Settings, account: UUID, q: str, *, limit: int, from_ms: int | None, to_ms: int | None) -> list[dict[str, Any]]:
    """`types: ["files"]` of /threads/search: the account's files (not deleted) whose name matches the query or one of its variants,
    newest first. Database only: works whatever the engine supports. Never the content."""
    pats = name_patterns(q)
    if not pats:
        return []
    with bt._db(settings) as conn, bt._scoped(conn, account):  # noqa: SLF001
        rows = conn.execute(
            f"SELECT {_COLS}, t.legacy, t.hidden_at IS NULL FROM basht_files f LEFT JOIN basht_threads t "
            "ON t.account_id = f.account_id AND t.id = f.thread_id "
            f"WHERE f.state <> 'deleted' AND {NAME_NORM_SQL} ILIKE ANY(%s) "
            "AND (%s::bigint IS NULL OR f.created_at >= to_timestamp(%s::double precision / 1000.0)) "
            "AND (%s::bigint IS NULL OR f.created_at <= to_timestamp(%s::double precision / 1000.0)) "
            "ORDER BY f.created_at DESC, f.id DESC LIMIT %s",
            (pats, from_ms, from_ms, to_ms, to_ms, min(limit, SEARCH_SCAN))).fetchall()
    out = []
    for r in rows:
        f = _file(r)
        tid = _tid(f, r[16], r[17])
        out.append({"type": "file", "file_id": str(f.id), "name": f.name, "kind": f.kind, "tid": tid, "at": _ms(f.created_at)})
    return out


def _tid(f: FileRow, legacy: bool | None, visible: bool | None) -> str | None:
    if f.thread_id is None or legacy is None or not visible:
        return None
    return bt.LEGACY_TID if legacy else f.thread_id.hex


# ── list, download, delete ─────────────────────────────────────────────────────────────────────────────────────────────────────
KindName = Literal["pdf", "txt", "md", "csv", "json", "docx", "xlsx", "pptx", "xls"]


class ListBody(BaseModel):
    direction: Literal["in", "out"] | None = None
    kind: KindName | None = None
    kinds: list[KindName] | None = Field(None, min_length=1, max_length=8)  # several kinds at once (the app's «نصوص», «جداول»)
    q: str | None = Field(None, min_length=1, max_length=200)
    thread: str | None = Field(None, min_length=1, max_length=40)
    before: str | None = Field(None, max_length=200)
    # the order of the whole library (not of one loaded page): newest (default), oldest, name (folded like the search), size (largest first)
    sort: Literal["new", "old", "name", "size"] = "new"
    limit: int = Field(30, ge=1, le=LIST_LIMIT)


class IdBody(BaseModel):
    id: str = Field(min_length=1, max_length=40)


def _cursor_out(f: FileRow, sort: str = "new") -> str:
    raw = json.dumps({"t": f.created_at.isoformat(), "i": str(f.id), "s": sort}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _cursor_in(v: str, sort: str = "new") -> tuple[datetime, UUID]:
    """The keyset position after the last row of a page. A cursor belongs to the sort it was made under (a cursor of another order is refused)."""
    try:
        j = json.loads(base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)))
        if not isinstance(j, dict) or not isinstance(j.get("t"), str) or not isinstance(j.get("i"), str):
            raise ValueError
        if j.get("s", "new") != sort:
            raise ValueError
        at = datetime.fromisoformat(j["t"])
        if at.tzinfo is None:
            raise ValueError
        return at, UUID(j["i"])
    except (ValueError, TypeError, binascii.Error):
        raise _no(400, "bad_request", reason="bad_cursor") from None


# ORDER BY and the keyset condition of each sort (the rows after the cursor row, by id, so a name/size key never travels in the cursor)
_SORTS = {
    "new": ("f.created_at DESC, f.id DESC", "(f.created_at, f.id) < (%s, %s)"),
    "old": ("f.created_at ASC, f.id ASC", "(f.created_at, f.id) > (%s, %s)"),
    "size": ("f.size DESC, f.id DESC", "(f.size, f.id) < (SELECT s.size, s.id FROM basht_files s WHERE s.id = %s)"),
    "name": (f"{NAME_NORM_SQL} ASC, f.id ASC", f"({NAME_NORM_SQL}, f.id) > (SELECT {NAME_NORM_SQL.replace('f.', 's.')}, s.id FROM basht_files s WHERE s.id = %s)"),
}


def _parse_id(v: str) -> UUID:
    if not FILE_ID_RE.fullmatch(v):
        raise _no(404, "not_found")
    return UUID(v)


@router.post("/list")
def list_files(body: ListBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """The owner's library (database only: works while the engine is down), newest first, deleted files never listed. Filters:
    direction, kind or kinds (<= 8 of the closed list), thread (a tid of the owner's own), q (the name, with the Arabic variants of search). Keyset cursor `before`."""
    account = bt._account(call)  # noqa: SLF001
    after = _cursor_in(body.before, body.sort) if body.before else None
    tid = bt.parse_tid(body.thread) if body.thread else None
    q = arabic_query.clean(body.q) if body.q else None
    if body.q is not None and not q:
        raise _no(400, "bad_request", reason="bad_query")
    where, args = ["f.state <> 'deleted'"], []
    if body.direction:
        where.append("f.direction = %s")
        args.append(body.direction)
    if body.kind:
        where.append("f.kind = %s")
        args.append(body.kind)
    if body.kinds:  # with `kind` too, both apply (AND)
        where.append("f.kind = ANY(%s)")
        args.append(list(dict.fromkeys(body.kinds)))
    if q:
        where.append(f"{NAME_NORM_SQL} ILIKE ANY(%s)")
        args.append(name_patterns(q) or ["%"])
    order_by, after_sql = _SORTS[body.sort]
    if after:
        where.append(after_sql)
        args += [after[0], after[1]] if body.sort in ("new", "old") else [after[1]]
    with bt._db(settings) as conn, bt._scoped(conn, account):  # noqa: SLF001
        if tid is not None:
            t = bt.find_thread(conn, account, tid, settings)
            if t is None:
                raise bt._not_found()  # noqa: SLF001
            where.append("f.thread_id = %s")
            args.append(t.id)
        rows = conn.execute(f"SELECT {_COLS}, t.legacy, t.hidden_at IS NULL FROM basht_files f LEFT JOIN basht_threads t "
                            "ON t.account_id = f.account_id AND t.id = f.thread_id "
                            f"WHERE {' AND '.join(where)} ORDER BY {order_by} LIMIT %s", (*args, body.limit + 1)).fetchall()
        now = conn.execute("SELECT now()").fetchone()[0]
        used = conn.execute("SELECT COALESCE(sum(size), 0) FROM basht_files WHERE direction = 'in' AND created_at > now() - interval '24 hours'"
                            ).fetchone()[0] if after is None else None
    more = len(rows) > body.limit
    rows = rows[: body.limit]
    items = []
    for r in rows:
        f = _file(r)
        v = file_view(f, now, _tid(f, r[16], r[17]))
        items.append({k: v[k] for k in ("id", "name", "kind", "mime", "size", "direction", "thread", "createdAt", "available", "state", "extract")})
    out: dict[str, Any] = {"items": items, "next": _cursor_out(_file(rows[-1]), body.sort) if more and rows else None}
    if used is not None:
        out["quota"] = {"used_bytes": int(used), "daily_bytes": DAILY_BYTES}
    _audit("list", status="ok", count=len(items))
    return out


def _owned_file(settings: Settings, account: UUID, fid: UUID, *, lock: bool = False) -> FileRow:
    with bt._db(settings) as conn, bt._scoped(conn, account):  # noqa: SLF001
        f = _file(conn.execute(f"SELECT {_COLS} FROM basht_files f WHERE f.id = %s" + (" FOR UPDATE" if lock else ""), (fid,)).fetchone())
    if f is None:
        raise _no(404, "not_found")
    return f


@router.get("/{file_id}")
def download(file_id: str, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """The original bytes, streamed from the engine (never buffered whole), named from the DATABASE (RFC 6266 / 5987), as an
    attachment with nosniff, a sandbox CSP and no-store. A deleted file is 404 gone; an engine without the file: 404 gone too."""
    account = bt._account(call)  # noqa: SLF001
    f = _owned_file(settings, account, _parse_id(file_id))
    if f.state == "deleted":
        raise _no(404, "gone")
    _engine_ready()
    cfg = bc._config()  # noqa: SLF001
    if cfg is None:
        raise _no(503, "basht_unconfigured")
    base, token = cfg
    req = engine_request(base, f"/files/{f.engine_id}", method="GET", data=None,
                         headers={"Authorization": f"Bearer {token}", "Accept": "*/*", "User-Agent": "basht-app/1"})
    try:
        res = bc.urlopen(req, timeout=DOWNLOAD_TIMEOUT)
    except HTTPError as e:
        _audit("download", status="gone" if e.code == 404 else "basht_unavailable", kind=f.kind)
        raise _no(404, "gone") if e.code == 404 else _no(502, "basht_unavailable") from None
    except (URLError, TimeoutError, OSError, ValueError):
        _audit("download", status="basht_unavailable", kind=f.kind)
        raise _no(502, "basht_unavailable") from None
    length = res.headers.get("Content-Length") if getattr(res, "headers", None) is not None else None
    if (getattr(res, "status", 200) or 200) != 200 or (length is not None and length != str(f.size)):
        res.close()
        _audit("download", status="basht_unavailable", kind=f.kind)
        raise _no(502, "basht_unavailable")

    def body() -> Iterator[bytes]:
        sent = 0
        try:
            while sent < f.size:
                chunk = res.read(min(64 * 1024, f.size - sent))
                if not chunk:
                    break
                sent += len(chunk)
                yield chunk
        finally:
            res.close()

    _audit("download", status="ok", kind=f.kind, bytes=f.size)
    mime = KINDS[f.kind][0] if f.kind in KINDS else "application/octet-stream"
    return StreamingResponse(body(), media_type=mime + ("; charset=utf-8" if f.kind in TEXT_KINDS else ""),
                             background=BackgroundTask(res.close), headers={
        "Content-Length": str(f.size), "Content-Disposition": content_disposition(download_name(f.name, f.kind)),
        "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox", "Cache-Control": "no-store"})


class CancelBody(BaseModel):
    idem: str = Field(min_length=36, max_length=36)


@router.post("/cancel")
def cancel(body: CancelBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """The owner cancelled an upload (its chip was removed): whatever that Idempotency-Key brings, nothing is kept. Browsers differ in how far an
    abort travels (a Chromium upload can be fully buffered by the server before the abort, so the chain never sees it): the cancel NAMES the upload.
      - its file is already staged here -> deleted (never one that went into a message);
      - nothing recorded yet (the upload is still on its way) -> a `deleted` marker row under the same id: the upload that lands afterwards finds
        it, its engine copy is deleted and it is refused with the generic 409 `conflict` (nobody is waiting for that answer);
      - already deleted, with a real engine copy -> the engine delete is RETRIED (a first one may have failed; `/delete` does the same);
      - sent / failed / a marker -> untouched.
    A marker is one small `deleted` row per cancelled key (never listed, searched or counted by the quota; the table has no DELETE grant by design).
    Serialized with the recording of an upload (the same per-account lock), so one of the two always sees the other."""
    account = bt._account(call)  # noqa: SLF001
    if not FILE_ID_RE.fullmatch(body.idem):
        raise _no(400, "bad_request", reason="bad_idempotency_key")
    row_id = uuid5(FILES_NS, f"{account}:{body.idem}")
    engine_id = None
    with bt._db(settings) as conn, bt._scoped(conn, account):  # noqa: SLF001
        bt._lock(conn, LOCK_FILES_QUOTA, account)  # noqa: SLF001
        f = _file(conn.execute(f"SELECT {_COLS} FROM basht_files f WHERE f.id = %s FOR UPDATE", (row_id,)).fetchone())
        if f is None:
            conn.execute(
                "INSERT INTO basht_files (id, account_id, engine_id, direction, name, kind, mime, size, sha256, state, deleted_at) "
                "VALUES (%s, %s, %s, 'in', 'cancelled', 'txt', 'text/plain', 0, %s, 'deleted', now()) ON CONFLICT DO NOTHING",
                (row_id, account, row_id.hex, "0" * 64))
            outcome = "marked"
        elif f.state == "staged":
            conn.execute("UPDATE basht_files SET state = 'deleted', deleted_at = now() WHERE id = %s", (row_id,))
            engine_id, outcome = f.engine_id, "deleted"
        elif f.state == "deleted" and f.engine_id != row_id.hex:
            engine_id, outcome = f.engine_id, "retried"      # a real engine copy whose first delete may have failed
        else:
            outcome = "untouched"
    if engine_id and engine_mode() == "on":
        bt.engine_json("DELETE", f"/files/{engine_id}", timeout=DELETE_TIMEOUT)
    _audit("cancel", status=outcome)
    return {"cancelled": outcome != "untouched", "outcome": outcome}


@router.post("/delete")
def delete(body: IdBody, settings: Settings = Depends(get_settings), call: ServiceCall = Depends(gate)):
    """The owner deletes a file: the row becomes `deleted` FIRST (it is never listed, searched, sent or downloaded again), then the
    engine deletes the original and its derivative (idempotent there too). Repeating the call retries the engine delete only."""
    account = bt._account(call)  # noqa: SLF001
    fid = _parse_id(body.id)
    with bt._db(settings) as conn, bt._scoped(conn, account):  # noqa: SLF001
        f = _file(conn.execute(f"SELECT {_COLS} FROM basht_files f WHERE f.id = %s FOR UPDATE", (fid,)).fetchone())
        if f is None:
            raise _no(404, "not_found")
        was = f.state
        if f.state != "deleted":
            conn.execute("UPDATE basht_files SET state = 'deleted', deleted_at = now() WHERE id = %s", (fid,))
    engine_deleted = False
    if engine_mode() == "on":
        a = bt.engine_json("DELETE", f"/files/{f.engine_id}", timeout=DELETE_TIMEOUT)
        engine_deleted = a.status in (200, 204, 404)
    _audit("delete", status="ok", kind=f.kind, was=was, engine=engine_deleted)
    return {"id": str(fid), "deleted": True, "engine_deleted": engine_deleted}
