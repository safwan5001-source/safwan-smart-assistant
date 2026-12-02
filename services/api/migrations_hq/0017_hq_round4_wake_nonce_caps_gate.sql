-- HQ track 0017 (CP tools, round 4: independent security review of the round-3 owner decisions).
--   (D) No capability on stored-but-unenforced caps, at the DATABASE: an hq.grants row may not name an operation that overlaps a row of
--       the grant vocabulary (hq.grantable_operations) whose caps no executor enforces (caps_enforced = false). This closes POST /grants
--       (owner AND main) as a way around the vocabulary gate: operations that carry caps are not grantable at all until enforced.
--       Operations outside the vocabulary (plain tool allowances) are unaffected. (Owner decision 12 of CP_TOOLS_DESIGN.md is reversed.)
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role; `python -m app.hq.migrate rollback --confirm-drop-hq` drops the WHOLE track)
--   DROP TRIGGER IF EXISTS grants_caps_gate ON hq.grants;
--   DROP FUNCTION IF EXISTS hq.grants_caps_gate();
--   DROP FUNCTION IF EXISTS hq.operation_caps_unenforced(text);
--   DELETE FROM hq.schema_migrations WHERE version = '0017';
-- ROLLBACK-END

-- ── (D) no grant row on caps that nothing enforces ────────────────────────────────────────────────────────────────────────
-- true when the grant operation `p_op` (exact, or `prefix*`) OVERLAPS a vocabulary row whose caps are not enforced: an exact name that
-- the row covers, or a wildcard whose prefix reaches into the row (e.g. `broker__*` overlaps `broker__media_*`).
CREATE FUNCTION hq.operation_caps_unenforced(p_op text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  WITH o AS (SELECT pg_catalog.right(p_op, 1) = '*' AS wild,
                    CASE WHEN pg_catalog.right(p_op, 1) = '*' THEN pg_catalog.left(p_op, pg_catalog.length(p_op) - 1) ELSE p_op END AS pre)
  SELECT EXISTS (
    SELECT 1 FROM hq.grantable_operations g, o
     CROSS JOIN LATERAL (SELECT pg_catalog.right(g.pattern, 1) = '*' AS wild,
                                CASE WHEN pg_catalog.right(g.pattern, 1) = '*' THEN pg_catalog.left(g.pattern, pg_catalog.length(g.pattern) - 1)
                                     ELSE g.pattern END AS pre) v
     WHERE NOT g.caps_enforced
       AND CASE
             WHEN NOT o.wild AND NOT v.wild THEN o.pre = v.pre
             WHEN NOT o.wild AND v.wild     THEN pg_catalog.starts_with(o.pre, v.pre)
             WHEN o.wild AND NOT v.wild     THEN pg_catalog.starts_with(v.pre, o.pre)
             ELSE pg_catalog.starts_with(o.pre, v.pre) OR pg_catalog.starts_with(v.pre, o.pre)
           END)
$$;

CREATE FUNCTION hq.grants_caps_gate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE v_op text;
BEGIN
  FOREACH v_op IN ARRAY NEW.operations LOOP
    IF hq.operation_caps_unenforced(v_op) THEN
      RAISE EXCEPTION 'operation caps not enforced: %', v_op USING ERRCODE = 'HQ422';
    END IF;
  END LOOP;
  RETURN NEW;
END
$$;
CREATE TRIGGER grants_caps_gate BEFORE INSERT OR UPDATE OF operations ON hq.grants FOR EACH ROW EXECUTE FUNCTION hq.grants_caps_gate();

REVOKE ALL ON FUNCTION hq.operation_caps_unenforced(text), hq.grants_caps_gate() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.operation_caps_unenforced(text) TO safwan_app;
