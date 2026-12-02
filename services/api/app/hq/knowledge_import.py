"""Owner-only bulk import of knowledge seed records with a leak check (P2 Track C, item 7 support; HQ track 0007).

POST /knowledge/import {label, records: [{seed_key, version, scope_kind, tenant_id?, domain, title, body, source, confidence,
sensitivity}]} -> all-or-nothing:
  * leak check over title, body, source and domain of EVERY record before anything is written:
      - a GLOBAL record must contain no tenant identifier: no tenant id (as a token), no tenant display name, no owner-registered
        identifier marker of any tenant (hq.knowledge_leak_markers), and none of the built-in Saudi identifier shapes (VAT/TRN,
        IBAN, national id / iqama, mobile) - the DLP kinds the broker also blocks;
      - a TENANT record must contain no identifier of ANOTHER tenant (its own are fine);
      - NO record may contain a canary (owner-registered honeytokens; matched case-, separator- and space-insensitively);
    any finding -> 422 knowledge_leak_detected {findings: [{index, field, kind, tenant_id?}]} (the matched value is never echoed);
  * versioning per (scope, tenant, seed_key): the same version with the same content is `unchanged` (idempotent re-import), with
    other content 409 knowledge_version_conflict; a version below the newest is 409 knowledge_version_stale; a new version is
    inserted approved (owner) and the older approved versions of that key are retired;
  * an import row (hq.knowledge_imports) and an audit event record the batch (counts only).
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from uuid import uuid4

import psycopg

from .auth import Principal

MAX_RECORDS = 200
FIELDS = ("title", "body", "source", "domain")
_BUILTIN = {
    "vat_trn_sa": re.compile(r"(?<!\d)3\d{13}3(?!\d)"),
    "iban_sa": re.compile(r"(?i)\bSA\s?\d{2}(?:\s?[0-9A-Z]){20}\b"),
    "national_id_sa": re.compile(r"(?<!\d)[12]\d{9}(?!\d)"),
    "mobile_sa": re.compile(r"(?<!\d)(?:\+?966|00966|0)5\d{8}(?!\d)"),
}


def _err(status: int, code: str, **extra):
    from .store import HQError
    return HQError(status, code, **extra)


_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")   # Arabic-Indic + Extended (NFKC keeps them)
_PERSONAL_ID_HINT = re.compile(r"(?:هويه|هوية|اقامه|اقامة|سجل مدني|رقم مدني|iqama|national\s*id|\bid\s*(?:no|number|#)?\b|passport|جواز)")
_NUM_SEP = re.compile(r"(?<=\d)[\s\-./()\u00a0]+(?=\d)")


def _norm(s: str) -> str:
    """P2-R M5: the SAME folding as business.norm_text (NFKC, casefold, Arabic diacritics/tatweel removed, alef/yeh/teh-marbuta
    folded, zero-width/bidi marks removed) plus Arabic-Indic digits -> ASCII, so spelling variants of a tenant name match."""
    from .business import norm_text
    return norm_text(s).translate(_DIGITS)


def _numeric_view(raw: str) -> str:
    """Digits with their separators removed ('055 123 4567', '+966-55-123-4567', Arabic-Indic, zero-width) for the PII patterns."""
    return _NUM_SEP.sub("", _norm(raw).replace("\u2212", "-"))


def _squash(s: str) -> str:
    return re.sub(r"[\W_]+", "", _norm(s))


def _has_token(text: str, token: str) -> bool:
    return re.search(r"(?<![0-9a-z؀-ۿ])" + re.escape(token) + r"(?![0-9a-z؀-ۿ])", text) is not None


def content_sha(r: dict) -> str:
    keep = {k: r.get(k) for k in ("scope_kind", "tenant_id", "domain", "title", "body", "source", "confidence", "sensitivity")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def leak_findings(records: list[dict], tenants: list[dict], markers: list[dict]) -> list[dict]:
    """Pure: the leak check over a batch (tenants: {tenant_id, display_name}; markers: {tenant_id, kind, value})."""
    out: list[dict] = []
    tenant_ids = {t["tenant_id"]: t for t in tenants}
    canaries = [m for m in markers if m["kind"] == "canary"]
    idents = [m for m in markers if m["kind"] == "identifier"]
    for i, r in enumerate(records):
        own = r.get("tenant_id") if r.get("scope_kind") == "tenant" else None
        for field in FIELDS:
            raw = r.get(field) or ""
            text, squashed = _norm(raw), _squash(raw)
            for m in canaries:
                if _norm(m["value"]) in text or (len(_squash(m["value"])) >= 6 and _squash(m["value"]) in squashed):
                    out.append({"index": i, "field": field, "kind": "canary"})
            for tid, t in tenant_ids.items():
                if tid == own:
                    continue
                name = _norm(t.get("display_name") or "")
                sq = _squash(t.get("display_name") or "")
                if _has_token(text, tid) or (len(name) >= 3 and name in text) or (len(sq) >= 6 and sq in squashed):
                    out.append({"index": i, "field": field, "kind": "tenant_identifier", "tenant_id": tid})
            for m in idents:
                if m["tenant_id"] == own:
                    continue
                v = _norm(m["value"])
                if v in text or (len(_squash(m["value"])) >= 6 and _squash(m["value"]) in squashed):
                    out.append({"index": i, "field": field, "kind": "tenant_identifier", "tenant_id": m["tenant_id"]})
            # P2-R M5: personal identifiers (national id / iqama, mobile) are blocked in EVERY record: tenant knowledge is redacted too.
            # Company-level identifiers (VAT TRN, IBAN) may legitimately appear in that tenant's own records, so only global ones.
            views = (raw, unicodedata.normalize("NFKC", raw), _numeric_view(raw))
            for kind, rx in _BUILTIN.items():
                if own is not None and kind in ("vat_trn_sa", "iban_sa"):
                    continue
                if own is not None and kind == "national_id_sa":
                    # A 10-digit number is also the shape of a commercial registration (CR), which a tenant's own records may hold:
                    # in tenant records a national id / iqama is flagged when it is labelled as a personal id.
                    if any(rx.search(v) for v in views) and _PERSONAL_ID_HINT.search(_norm(raw)):
                        out.append({"index": i, "field": field, "kind": kind})
                    continue
                if any(rx.search(v) for v in views):
                    out.append({"index": i, "field": field, "kind": kind})
    seen, uniq = set(), []
    for f in out:
        key = tuple(sorted(f.items()))
        if key not in seen:
            seen.add(key)
            uniq.append(f)
    return uniq


def import_records(conn: psycopg.Connection, p: Principal, *, label: str, records: list[dict]) -> dict:
    from .store import _all, _one, audit, require_owner

    require_owner(p)
    if not 1 <= len(records) <= MAX_RECORDS:
        raise _err(422, "knowledge_import_size")
    keys = [((r.get("tenant_id") or ""), r["seed_key"], r["version"]) for r in records]
    if len(set(keys)) != len(keys):
        raise _err(422, "knowledge_import_duplicate_key")
    for r in records:
        if (r["scope_kind"] == "global") != (r.get("tenant_id") is None):
            raise _err(422, "scope_kind_tenant_mismatch")
    tenants = _all(conn, "SELECT tenant_id, display_name FROM hq.tenants")
    known = {t["tenant_id"] for t in tenants}
    if any(r.get("tenant_id") and r["tenant_id"] not in known for r in records):
        raise _err(422, "unknown_tenant")
    markers = _all(conn, "SELECT tenant_id, kind, value FROM hq.knowledge_leak_markers")
    findings = leak_findings(records, tenants, markers)
    if findings:
        raise _err(422, "knowledge_leak_detected", findings=findings[:50])
    conn.execute("SELECT pg_advisory_xact_lock(72620247)")   # one import at a time: version decisions are consistent
    batch_id, inserted, unchanged, retired = str(uuid4()), 0, 0, 0
    for r in records:
        sha = content_sha(r)
        same = _one(conn, "SELECT pk, content_sha256 FROM hq.knowledge_records WHERE coalesce(tenant_id, '') = %s AND seed_key = %s"
                          " AND version = %s", (r.get("tenant_id") or "", r["seed_key"], r["version"]))
        if same is not None:
            if same["content_sha256"] != sha:
                raise _err(409, "knowledge_version_conflict", seed_key=r["seed_key"], version=r["version"])
            unchanged += 1
            continue
        newest = _one(conn, "SELECT max(version) AS v FROM hq.knowledge_records WHERE coalesce(tenant_id, '') = %s AND seed_key = %s",
                      (r.get("tenant_id") or "", r["seed_key"]))
        if newest["v"] is not None and newest["v"] > r["version"]:
            raise _err(409, "knowledge_version_stale", seed_key=r["seed_key"], version=r["version"], newest=newest["v"])
        retired += conn.execute("UPDATE hq.knowledge_records SET status = 'retired' WHERE coalesce(tenant_id, '') = %s"
                                " AND seed_key = %s AND status = 'approved'", (r.get("tenant_id") or "", r["seed_key"])).rowcount
        conn.execute("INSERT INTO hq.knowledge_records (scope_kind, tenant_id, domain, title, body, source, confidence, sensitivity,"
                     " version, status, proposed_by, approved_by, seed_key, seed_batch, content_sha256)"
                     " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'approved', 'owner', %s, %s, %s, %s)",
                     (r["scope_kind"], r.get("tenant_id"), r["domain"], r["title"], r["body"], r["source"], r["confidence"],
                      r["sensitivity"], r["version"], p.ref, r["seed_key"], batch_id, sha))
        inserted += 1
    _one(conn, "INSERT INTO hq.knowledge_imports (batch_id, label, imported_by, records, inserted, unchanged, retired)"
               " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING batch_id", (batch_id, label, p.ref, len(records), inserted, unchanged, retired))
    audit(conn, p, "knowledge.import", "ok", detail={"batch": str(batch_id), "label": label[:120], "records": len(records),
                                                     "inserted": inserted, "unchanged": unchanged, "retired": retired})
    return {"batch_id": batch_id, "records": len(records), "inserted": inserted, "unchanged": unchanged, "retired": retired}


def add_marker(conn: psycopg.Connection, p: Principal, *, tenant: str | None, kind: str, value: str) -> dict:
    from .store import _one, audit, require_owner

    require_owner(p)
    try:
        with conn.transaction():
            row = _one(conn, "INSERT INTO hq.knowledge_leak_markers (tenant_id, kind, value, created_by) VALUES (%s, %s, %s, %s)"
                             " RETURNING marker_id, tenant_id, kind, created_at", (tenant, kind, value, p.ref))
    except (psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation):
        raise _err(422, "leak_marker_invalid") from None
    audit(conn, p, "knowledge.leak_marker", "added", tenant=tenant, detail={"marker": row["marker_id"], "kind": kind})
    return row   # never echoes the value
