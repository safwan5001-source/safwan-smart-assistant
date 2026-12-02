"""Phase 4 (track V2, HQ track 0011): the visual identity asset registry.

  POST /visual-assets/propose  a TD-A agent with draft access to the tenant (ibdaa, rawaj, main) or the owner: register a new VERSION
                               of a brand asset (sha256 of the exact file, media type, storage reference, protected regions, rules).
                               It starts `proposed`; content is immutable (a change is a new version).
  POST /visual-assets/decide   OWNER only: approve / reject a proposal, or retire an approved version. Approving a new version
                               retires the previously approved version of the same name in the same transaction (one approved
                               version per name, enforced by a unique index).
  POST /visual-assets/list     anyone who can read the tenant: all versions (status filter optional).
  POST /visual-assets/gate     the broker (for the TD-A agent it executes for), an agent with read access, or the owner: the APPROVED
                               set only, which the visual quality gate compares a deliverable against (logo hash, protected regions,
                               palette / typography rules).
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from .auth import Principal

_COLS = ("asset_id, name, version, kind, sha256, media_type, storage_ref, protected_regions, rules, status, proposed_by,"
         " decided_by, decided_at, created_at")
DECISIONS = {"approve": ("proposed", "approved"), "reject": ("proposed", "rejected"), "retire": ("approved", "retired")}


def _err(status: int, code: str, **extra: Any):
    from .store import HQError
    return HQError(status, code, **extra)


def _valid_regions(regions: list[dict]) -> bool:
    for r in regions:
        if set(r) - {"x", "y", "w", "h", "label"} or not all(k in r for k in ("x", "y", "w", "h")):
            return False
        x, y, w, h = (r[k] for k in ("x", "y", "w", "h"))
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y, w, h)):
            return False
        if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 1 and x + w <= 1.0001 and y + h <= 1.0001):
            return False
        if "label" in r and (not isinstance(r["label"], str) or len(r["label"]) > 60):
            return False
    return True


def propose(conn: psycopg.Connection, p: Principal, *, tenant: str, name: str, kind: str, sha256: str, media_type: str,
            storage_ref: str, protected_regions: list[dict], rules: dict) -> dict:
    from .store import _one, audit, require_tenant

    if p.is_broker or p.is_dispatcher or p.is_overseer:
        raise _err(403, "visual_asset_propose_forbidden", tenant=tenant)
    if not p.is_owner and p.gateway != "TD-A":
        raise _err(403, "visual_asset_propose_forbidden", tenant=tenant)
    require_tenant(conn, tenant, "draft")
    if not _valid_regions(protected_regions):
        raise _err(422, "protected_regions_invalid", tenant=tenant)
    conn.execute("SELECT pg_advisory_xact_lock(726202411, hashtext(%s || '|' || %s))", (tenant, name))
    same = _one(conn, f"SELECT {_COLS} FROM hq.visual_assets WHERE tenant_id = %s AND name = %s AND sha256 = %s"
                      " AND status IN ('proposed', 'approved') ORDER BY version DESC LIMIT 1", (tenant, name, sha256))
    if same is not None:                                    # idempotent: the same file is never registered twice
        if same["protected_regions"] != protected_regions or same["rules"] != rules or same["kind"] != kind:
            # P4 review L: a corrected region list / rules for the same file is never silently dropped
            raise _err(409, "visual_asset_exists_with_different_metadata", tenant=tenant, asset=str(same["asset_id"]))
        return {"created": False, "asset": same}
    version = conn.execute("SELECT coalesce(max(version), 0) + 1 FROM hq.visual_assets WHERE tenant_id = %s AND name = %s",
                           (tenant, name)).fetchone()[0]
    row = _one(conn, f"INSERT INTO hq.visual_assets (tenant_id, name, version, kind, sha256, media_type, storage_ref,"
                     f" protected_regions, rules, proposed_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_COLS}",
               (tenant, name, version, kind, sha256, media_type, storage_ref, Jsonb(protected_regions), Jsonb(rules), p.short_ref))
    audit(conn, p, "visual_asset.propose", "proposed", tenant=tenant, digest=sha256,
          detail={"asset": str(row["asset_id"]), "name": name, "version": version, "kind": kind})
    return {"created": True, "asset": row}


def decide(conn: psycopg.Connection, p: Principal, *, tenant: str, asset_id: UUID, decision: str, note: str | None) -> dict:
    from .store import _one, audit, require_owner

    require_owner(p)
    if decision not in DECISIONS:
        raise _err(422, "decision_invalid", tenant=tenant)
    cur = _one(conn, f"SELECT {_COLS} FROM hq.visual_assets WHERE tenant_id = %s AND asset_id = %s FOR UPDATE", (tenant, asset_id))
    if cur is None:
        raise _err(404, "visual_asset_not_found", tenant=tenant)
    want_from, to = DECISIONS[decision]
    if cur["status"] != want_from:
        raise _err(409, "illegal_visual_asset_transition", tenant=tenant, from_status=cur["status"], to_status=to)
    retired = None
    if to == "approved":
        prev = _one(conn, "UPDATE hq.visual_assets SET status = 'retired', decided_by = %s, decided_at = now()"
                          " WHERE tenant_id = %s AND name = %s AND status = 'approved' RETURNING asset_id, version",
                    (p.ref, tenant, cur["name"]))
        retired = prev
    row = _one(conn, f"UPDATE hq.visual_assets SET status = %s, decided_by = %s, decided_at = now()"
                     f" WHERE tenant_id = %s AND asset_id = %s RETURNING {_COLS}", (to, p.ref, tenant, asset_id))
    audit(conn, p, "visual_asset.decide", to, tenant=tenant, digest=cur["sha256"],
          detail={"asset": str(asset_id), "name": cur["name"], "version": cur["version"], "note": (note or "")[:200],
                  "retired": str(retired["asset_id"]) if retired else None})
    return {"asset": row, "retired": retired}


def list_assets(conn: psycopg.Connection, p: Principal, *, tenant: str, status: str | None) -> list[dict]:
    from .store import _all, require_tenant

    if p.is_broker or p.is_dispatcher:
        raise _err(403, "broker_route_forbidden" if p.is_broker else "dispatcher_route_forbidden", tenant=tenant)
    require_tenant(conn, tenant, "read")
    if status is None:
        return _all(conn, f"SELECT {_COLS} FROM hq.visual_assets WHERE tenant_id = %s ORDER BY name, version", (tenant,))
    return _all(conn, f"SELECT {_COLS} FROM hq.visual_assets WHERE tenant_id = %s AND status = %s ORDER BY name, version",
                (tenant, status))


def gate_set(conn: psycopg.Connection, p: Principal, *, tenant: str) -> list[dict]:
    from .store import _all

    if p.is_dispatcher:
        raise _err(403, "dispatcher_route_forbidden", tenant=tenant)
    try:
        with conn.transaction():
            return _all(conn, "SELECT * FROM hq.visual_assets_for_gate(%s)", (tenant,))
    except psycopg.errors.InsufficientPrivilege:
        raise _err(403, "tenant_forbidden", tenant=tenant) from None
