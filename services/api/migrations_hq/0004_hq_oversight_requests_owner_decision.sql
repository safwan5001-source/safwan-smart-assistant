-- HQ track 0004 (R1.3 final fixes for the re-verification R5: L5).
-- Additive, HQ track only: 0001..0003 are applied files and are never edited. Same hardening as before: functions pin
-- search_path = pg_catalog, pg_temp and schema-qualify every relation; identity comes only from the verified principal settings.

-- ── L5: an overseer's evidence / remediation request leaves `proposed` only by an OWNER decision ─────────────────────────
-- R5 probe V9: main accepted and started haseen's remediation_request, and mimar's broker reserve on it then executed, so an
-- overseer could get work executed with main's cooperation alone. From now on, for tasks of kind evidence_request /
-- remediation_request (created only by miyar / haseen, or by the owner):
--   * only the owner moves them out of `proposed` (accept, queue, assign or cancel);
--   * only the owner sets or changes their assignee;
--   * once the owner assigned one, a non-owner principal may move its state only if it IS the assignee (main has no
--     coordinator powers over it).
-- effect_status bookkeeping (no state / assignee change) is unaffected.
CREATE FUNCTION hq.tasks_oversight_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF OLD.kind IN ('evidence_request', 'remediation_request') AND NOT hq.is_owner() THEN
    IF OLD.state = 'proposed' AND NEW.state IS DISTINCT FROM OLD.state THEN
      RAISE EXCEPTION 'an oversight request leaves proposed only by an owner decision' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.assignee IS DISTINCT FROM OLD.assignee THEN
      RAISE EXCEPTION 'only the owner assigns an oversight request' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state AND OLD.assignee IS DISTINCT FROM hq.current_agent() THEN
      RAISE EXCEPTION 'only the assignee moves an accepted oversight request' USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER tasks_oversight_guard BEFORE UPDATE ON hq.tasks FOR EACH ROW EXECUTE FUNCTION hq.tasks_oversight_guard();

-- The request kinds mark oversight-originated tasks: TD-A agents (main included) may insert `work` only; overseers keep the
-- 0003 rule (request kinds only, always `proposed`, read access); the owner may insert any kind; the broker none.
DROP POLICY tasks_insert ON hq.tasks;
CREATE POLICY tasks_insert ON hq.tasks FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND (
                hq.is_owner()
             OR (NOT hq.is_overseer() AND kind = 'work' AND hq.agent_can_access(tenant_id, 'draft'))
             OR (hq.is_overseer() AND kind IN ('evidence_request', 'remediation_request') AND state = 'proposed'
                 AND hq.agent_can_access(tenant_id, 'read'))));

REVOKE ALL ON FUNCTION hq.tasks_oversight_guard() FROM PUBLIC;
