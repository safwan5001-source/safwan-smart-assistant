"""Cross-task duplicate external operations (P2 Track C, item 6): the tenant-scoped business fingerprint ledger.

The control plane computes the fingerprint itself from the business fields the executor (broker) or the plugin sends with a
reservation; a caller never sends a fingerprint. Normalisation is deliberately conservative (it can only make two descriptions of
the SAME operation collide, never split one operation into two): Unicode NFKC + casefold + whitespace collapse, Arabic tatweel
and diacritics removed and alef / yeh / teh-marbuta variants folded; amounts as exact decimals without trailing zeros; dates as
YYYY-MM-DD; a missing currency is the tenant default (SAR); line items as a sorted multiset; OPERATIONAL ids (request / effect /
task / trace / run ids, nonces), notes and timestamps dropped from generic payloads (the broker writes the effect id into a
document's notes, so notes must never distinguish two copies of one operation). BUSINESS ids (customer_id, client_id, item_id,
invoice_id, ...) are kept: two payloads for different customers never collide (P2-R M6; fingerprint v2).

Scope (P2-R M6): this is a DOUBLE-SUBMIT guard for the same operation described the same way (retries, a second task, a second
agent, the legacy path). It is not fraud protection: a deliberately different description (an extra field, another date, a
counterparty by id instead of by name) is a different fingerprint by design. Oversight (Miyar) and the effects ledger cover the rest.

Families (migrations_hq/0005): invoice / estimate / credit_note, payment, journal, generic. Window per family: hq.limits
`business_fp_window_seconds_<kind>`. Blocking states: effect pending / in_flight / confirmed / unknown; legacy reserved /
confirmed / unknown. Override: owner, single use, bound to (tenant, kind, fingerprint, payload_digest[, task]).
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

import psycopg

from .auth import Principal

KINDS = ("invoice", "estimate", "credit_note", "payment", "journal", "generic")
DOC_KINDS = ("invoice", "estimate", "credit_note")
FINGERPRINT_VERSION = 2                    # v2 (P2-R M6): business *_id keys kept; missing currency = DEFAULT_CURRENCY
FP_LOCK = 72_620_245                      # advisory-lock namespace (two-int form): one (tenant, kind, fingerprint) at a time
BLOCKING_EFFECT_STATES = ("pending", "in_flight", "confirmed", "unknown")
MAX_LINES = 500
MAX_DEPTH = 6
DEFAULT_CURRENCY = "SAR"
_IGNORED_GENERIC_KEYS = {"id", "ids", "uuid", "notes", "note", "comment", "comments", "memo", "remarks", "idempotency_key",
                         "idempotencykey", "request_id", "requestid", "client_msg_id", "message_id", "nonce", "ts", "timestamp",
                         "created_at", "updated_at", "effect_id", "task_id", "trace_id", "run_id", "session_id", "proposal_ref",
                         "correlation_id"}
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T ].*)?")
_AR_DIACRITICS = re.compile("[ؐ-ًؚ-ٰٟۖ-ۭـ]")
_AR_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي",
                          "ة": "ه", "ؤ": "و", "ئ": "ي"})


class FingerprintInvalid(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def norm_text(v: Any) -> str:
    if not isinstance(v, str):
        raise FingerprintInvalid("text_expected")
    s = unicodedata.normalize("NFKC", v).casefold()
    s = _AR_DIACRITICS.sub("", s).translate(_AR_FOLD)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Cf")   # bidi / zero-width marks
    return " ".join(s.split())


def norm_amount(v: Any) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float, str, Decimal)):
        raise FingerprintInvalid("amount_expected")
    try:
        d = Decimal(str(v).strip().replace(",", ""))
    except InvalidOperation:
        raise FingerprintInvalid("amount_expected") from None
    if not d.is_finite() or abs(d) >= Decimal("1e15"):
        raise FingerprintInvalid("amount_out_of_range")
    d = d.normalize()
    return "0" if d == 0 else format(d, "f")


def norm_date(v: Any) -> str:
    if isinstance(v, datetime):
        v = v.date().isoformat()
    elif isinstance(v, date):
        v = v.isoformat()
    m = _DATE.fullmatch(v.strip()) if isinstance(v, str) else None
    if not m:
        raise FingerprintInvalid("date_expected")
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        raise FingerprintInvalid("date_expected") from None


def _ref(v: Any, what: str) -> str:
    """An entity reference: {"id": ...} wins over {"name": ...}; a bare string/number is a name / id."""
    if isinstance(v, dict):
        if v.get("id") not in (None, ""):
            return "id:" + norm_text(str(v["id"]))
        if v.get("name") not in (None, ""):
            return "name:" + norm_text(v["name"])
        raise FingerprintInvalid(f"{what}_required")
    if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip():
        return "ref:" + norm_text(str(v))
    raise FingerprintInvalid(f"{what}_required")


def _currency(v: Any) -> str:
    if v in (None, ""):
        return DEFAULT_CURRENCY
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z]{3}", v.strip()):
        raise FingerprintInvalid("currency_invalid")
    return v.strip().upper()


def _lines(v: Any, kind: str) -> list[list[str]]:
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_LINES:
        raise FingerprintInvalid("lines_invalid")
    out = []
    for line in v:
        if not isinstance(line, dict):
            raise FingerprintInvalid("lines_invalid")
        if kind == "journal":
            out.append([_ref(line.get("account"), "account"), norm_amount(line.get("debit", 0)), norm_amount(line.get("credit", 0))])
        else:
            item = line.get("item_id") if line.get("item_id") not in (None, "") else line.get("description", line.get("name"))
            item_ref = ("id:" + norm_text(str(item))) if line.get("item_id") not in (None, "") else ("text:" + norm_text(item or ""))
            out.append([item_ref, norm_amount(line.get("quantity", 1)), norm_amount(line.get("unit_price", line.get("price", 0))),
                        norm_amount(line.get("discount", 0)), norm_amount(line.get("tax", line.get("tax_rate", 0)))])
    return sorted(out)


def _canon_generic(v: Any, depth: int = 0) -> Any:
    if depth > MAX_DEPTH:
        raise FingerprintInvalid("payload_too_deep")
    if isinstance(v, dict):
        return {str(k): _canon_generic(x, depth + 1) for k, x in sorted(v.items(), key=lambda kv: str(kv[0]))
                if str(k).casefold() not in _IGNORED_GENERIC_KEYS}
    if isinstance(v, list):
        if len(v) > MAX_LINES:
            raise FingerprintInvalid("payload_too_large")
        return [_canon_generic(x, depth + 1) for x in v]
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float, Decimal)):
        return "n:" + norm_amount(v)
    if isinstance(v, str):
        return norm_text(v)
    raise FingerprintInvalid("payload_invalid")


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def compute(business: dict) -> tuple[str, str]:
    """(kind, fingerprint) of the business description. Raises FingerprintInvalid (-> 422 business_fingerprint_invalid)."""
    if not isinstance(business, dict):
        raise FingerprintInvalid("business_expected")
    kind = business.get("kind")
    if kind not in KINDS:
        raise FingerprintInvalid("kind_invalid")
    if kind in DOC_KINDS:
        lines = _lines(business.get("lines"), kind)
        body = {"counterparty": _ref(business.get("counterparty"), "counterparty"), "date": norm_date(business.get("date")),
                "currency": _currency(business.get("currency")), "total": norm_amount(business.get("total")),
                "lines": _sha(lines)}
    elif kind == "payment":
        body = {"target": _ref(business.get("target"), "target"), "target_type": norm_text(str(business.get("target_type", ""))),
                "amount": norm_amount(business.get("amount")), "date": norm_date(business.get("date")),
                "currency": _currency(business.get("currency"))}
    elif kind == "journal":
        lines = _lines(business.get("lines"), kind)
        if not lines:
            raise FingerprintInvalid("lines_required")
        body = {"date": norm_date(business.get("date")), "currency": _currency(business.get("currency")), "lines": _sha(lines)}
    else:
        payload = business.get("payload")
        if not isinstance(payload, dict) or not payload:
            raise FingerprintInvalid("payload_required")
        body = {"payload": _canon_generic(payload)}
    return kind, _sha({"v": FINGERPRINT_VERSION, "kind": kind, **body})


# ── ledger operations (inside hq_transaction) ───────────────────────────────────────────────────────────────────────────
def lock(conn: psycopg.Connection, tenant: str, kind: str, fp: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (FP_LOCK, f"{tenant}|{kind}|{fp}"))


def blocking(conn: psycopg.Connection, tenant: str, kind: str, fp: str, exclude_effect: UUID | str | None = None) -> dict | None:
    row = conn.execute("SELECT * FROM hq.business_fp_blocking(%s, %s, %s, %s)", (tenant, kind, fp, exclude_effect)).fetchone()
    if row is None:
        return None
    return {"fingerprint_id": str(row[0]), "source": row[1], "state": row[2], "task_id": str(row[3]) if row[3] else None,
            "effect_id": str(row[4]) if row[4] else None, "window_seconds": row[6]}


def guard(conn: psycopg.Connection, p: Principal, *, tenant: str, kind: str, fp: str, payload_digest: str,
          task_id: UUID | str | None, exclude_effect: UUID | str | None = None) -> str | None:
    """Raise 409 duplicate_business_operation unless no live operation matches, or an owner override for exactly this request
    exists (consumed here, in the caller's transaction). Returns the consumed override id, if any. Caller holds lock()."""
    from .store import HQError, audit   # store imports this module lazily: no import cycle

    block = blocking(conn, tenant, kind, fp, exclude_effect)
    if block is None:
        return None
    ov = conn.execute("SELECT hq.business_override_consume(%s, %s, %s, %s, %s)",
                      (tenant, kind, fp, payload_digest, task_id)).fetchone()[0]
    if ov is not None:
        audit(conn, p, "business.override_used", "used", tenant=tenant, task=task_id, digest=payload_digest,
              detail={"override": str(ov), "kind": kind, "fingerprint": fp, "blocking": block["fingerprint_id"]})
        return str(ov)
    raise HQError(409, "duplicate_business_operation", tenant=tenant, task=UUID(str(task_id)) if task_id else None, kind=kind,
                  fingerprint=fp, blocking_fingerprint_id=block["fingerprint_id"], blocking_state=block["state"],
                  blocking_source=block["source"], blocking_task_id=block["task_id"], window_seconds=block["window_seconds"])


_FP_COLS = ("tenant_id, fingerprint_id, kind, fingerprint, action_class, source, effect_id, task_id, agent_id, proposal_ref,"
            " payload_digest, state, effect_ref, override_id, created_by, created_at, updated_at, resolved_by")


def _compute_or_422(business: dict, tenant: str | None) -> tuple[str, str]:
    from .store import HQError

    try:
        return compute(business)
    except FingerprintInvalid as e:
        raise HQError(422, "business_fingerprint_invalid", tenant=tenant, reason=e.reason) from None


def check(conn: psycopg.Connection, p: Principal, *, tenant: str, business: dict) -> dict:
    """Dry run (no lock, no write): would a reservation of this operation be refused as a duplicate right now?"""
    from .store import require_tenant

    kind, fp = _compute_or_422(business, tenant)
    require_tenant(conn, tenant, "write")
    block = blocking(conn, tenant, kind, fp)
    return {"kind": kind, "fingerprint": fp, "duplicate": block is not None,
            **({"blocking_state": block["state"], "blocking_source": block["source"],
                "blocking_fingerprint_id": block["fingerprint_id"], "window_seconds": block["window_seconds"]} if block else {})}


def legacy_reserve(conn: psycopg.Connection, p: Principal, *, tenant: str, proposal_ref: str, action: str, payload_digest: str,
                   business: dict) -> dict:
    """The BROKER's legacy path (main's Daftra proposals in the broker console, outside HQ tasks): register the operation before
    executing it, under the same tenant-wide duplicate rule as HQ effects. Idempotent per (tenant, proposal_ref)."""
    from .store import HQError, _one, audit, require_broker, require_tenant

    require_broker(p)
    kind, fp = _compute_or_422(business, tenant)
    require_tenant(conn, tenant, "write")
    lock(conn, tenant, kind, fp)
    existing = _one(conn, f"SELECT {_FP_COLS} FROM hq.business_fingerprints WHERE tenant_id = %s AND proposal_ref = %s",
                    (tenant, proposal_ref))
    if existing is not None:
        if (existing["kind"], existing["fingerprint"], existing["payload_digest"], existing["action_class"]) != \
                (kind, fp, payload_digest, action):
            raise HQError(409, "proposal_ref_reused_with_different_operation", tenant=tenant)
        return {"reserved": False, "replay": True, "fingerprint": existing}
    override = guard(conn, p, tenant=tenant, kind=kind, fp=fp, payload_digest=payload_digest, task_id=None)
    row = _one(conn, f"INSERT INTO hq.business_fingerprints (tenant_id, kind, fingerprint, action_class, source, agent_id,"
                     f" proposal_ref, payload_digest, state, override_id, created_by)"
                     f" VALUES (%s, %s, %s, %s, 'legacy', %s, %s, %s, 'reserved', %s, %s) RETURNING {_FP_COLS}",
               (tenant, kind, fp, action, p.agent_id, proposal_ref, payload_digest, override, p.short_ref))
    audit(conn, p, "business.legacy_reserve", "reserved", tenant=tenant, digest=payload_digest, risk="external-effect",
          detail={"fingerprint_id": row["fingerprint_id"], "kind": kind, "fingerprint": fp, "class": action, "override": override})
    return {"reserved": True, "replay": False, "fingerprint": row}


def legacy_resolve(conn: psycopg.Connection, p: Principal, *, tenant: str, fingerprint_id: UUID, outcome: str,
                   effect_ref: str | None) -> dict:
    """Broker: reserved -> confirmed (with the provider ref) | released (DEFINITE failure: nothing was created) | unknown.
    Owner: additionally unknown -> confirmed | released (reconciliation). The database guard enforces the same."""
    from .store import HQError, _one, audit, require_tenant

    if not (p.is_owner or p.is_broker):
        raise HQError(403, "legacy_outcome_broker_or_owner_only", tenant=tenant)
    require_tenant(conn, tenant, "write")
    row = _one(conn, f"SELECT {_FP_COLS} FROM hq.business_fingerprints WHERE tenant_id = %s AND fingerprint_id = %s"
                     " AND source = 'legacy' FOR UPDATE", (tenant, fingerprint_id))
    if row is None:
        raise HQError(404, "fingerprint_not_found", tenant=tenant)
    state = {"confirmed": "confirmed", "failed": "released", "unknown": "unknown"}[outcome]
    if state == "confirmed" and not effect_ref:
        raise HQError(422, "effect_ref_required", tenant=tenant)
    if row["state"] == state and (state != "confirmed" or row["effect_ref"] == effect_ref):
        return row   # idempotent
    if row["state"] == "unknown" and not p.is_owner:
        raise HQError(409, "fingerprint_requires_owner_reconcile", tenant=tenant)
    if not (row["state"] == "reserved" or (row["state"] == "unknown" and state in ("confirmed", "released"))):
        raise HQError(409, "illegal_fingerprint_transition", tenant=tenant, state=row["state"])
    new = _one(conn, f"UPDATE hq.business_fingerprints SET state = %s, effect_ref = %s, resolved_by = %s"
                     f" WHERE tenant_id = %s AND fingerprint_id = %s RETURNING {_FP_COLS}",
               (state, effect_ref if state == "confirmed" else row["effect_ref"], p.ref, tenant, fingerprint_id))
    audit(conn, p, "business.legacy_resolve", state, tenant=tenant, digest=row["payload_digest"],
          detail={"fingerprint_id": str(fingerprint_id), "from": row["state"]})
    return new


def create_override(conn: psycopg.Connection, p: Principal, *, tenant: str, kind: str, fingerprint: str, payload_digest: str,
                    task_id: UUID | None, reason: str, ttl_seconds: int) -> dict:
    from .store import HQError, _one, audit, require_owner

    require_owner(p)
    if kind not in KINDS:
        raise HQError(422, "kind_invalid", tenant=tenant)
    try:
        with conn.transaction():
            row = _one(conn, "INSERT INTO hq.business_overrides (tenant_id, kind, fingerprint, payload_digest, task_id, reason, created_by,"
                             " expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))"
                             " RETURNING tenant_id, override_id, kind, fingerprint, payload_digest, task_id, reason, created_at, expires_at",
                       (tenant, kind, fingerprint, payload_digest, task_id, reason, p.ref, float(ttl_seconds)))
    except psycopg.errors.ForeignKeyViolation:
        raise HQError(422, "override_target_not_in_tenant", tenant=tenant) from None
    audit(conn, p, "business.override", "created", tenant=tenant, task=task_id, digest=payload_digest,
          detail={"override": row["override_id"], "kind": kind, "fingerprint": fingerprint})
    return row


def list_fingerprints(conn: psycopg.Connection, p: Principal, *, tenant: str, limit: int) -> list[dict]:
    from .store import _all, require_owner

    require_owner(p)
    return _all(conn, f"SELECT {', '.join('f.' + c.strip() for c in _FP_COLS.split(','))},"
                      " coalesce(e.state, f.state) AS effective_state FROM hq.business_fingerprints f"
                      " LEFT JOIN hq.effects e ON e.tenant_id = f.tenant_id AND e.effect_id = f.effect_id"
                      " WHERE f.tenant_id = %s ORDER BY f.created_at DESC LIMIT %s", (tenant, limit))
