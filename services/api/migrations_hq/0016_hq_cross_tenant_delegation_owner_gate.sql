-- HQ track 0016 (owner decision 2026-12-02, C): a delegation that crosses tenants needs the OWNER.
-- When the delegating principal (BASHT / `main`, which has no session binding) creates a task for tenant X while the task it
-- delegates FROM (`parent_task_id`) belongs to tenant Y <> X, the task is created PROPOSED with owner_gate = 'cross_tenant' and the
-- origin (tenant Y, parent task) recorded. Only the OWNER can move such a task out of `proposed` (accept, queue, assign, cancel) and only
-- the owner can assign it; nothing wakes it before (the dispatcher leaves its dispatch pending, `awaiting_owner_acceptance`).
-- Delegations inside one tenant, owner-requested tasks and top-level delegations (no parent) are unchanged (the last are audited and
-- rate-limited by the API: docs/hq/CP_TOOLS_DESIGN.md section 12).
-- Additive: columns on hq.tasks, one guard trigger. 0001..0015 are not edited by it (0013 / 0014 were revised in place in round 4;
-- the rate-limit row below is renamed by 0017).
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role)
--   DROP TRIGGER IF EXISTS tasks_owner_gate_guard ON hq.tasks;
--   DROP FUNCTION IF EXISTS hq.tasks_owner_gate_guard();
--   ALTER TABLE hq.tasks DROP CONSTRAINT IF EXISTS tasks_owner_gate_origin;
--   ALTER TABLE hq.tasks DROP COLUMN IF EXISTS origin_task_id, DROP COLUMN IF EXISTS origin_tenant_id, DROP COLUMN IF EXISTS owner_gate;
--   DELETE FROM hq.limits WHERE name = 'delegations_without_parent_per_main_per_hour';
--   DELETE FROM hq.schema_migrations WHERE version = '0016';
-- ROLLBACK-END

ALTER TABLE hq.tasks ADD COLUMN owner_gate text CHECK (owner_gate IS NULL OR owner_gate = 'cross_tenant');
ALTER TABLE hq.tasks ADD COLUMN origin_tenant_id text;
ALTER TABLE hq.tasks ADD COLUMN origin_task_id uuid;
ALTER TABLE hq.tasks ADD CONSTRAINT tasks_owner_gate_origin
  CHECK ((owner_gate IS NULL) = (origin_tenant_id IS NULL AND origin_task_id IS NULL) AND (origin_tenant_id IS NULL OR origin_tenant_id <> tenant_id));

INSERT INTO hq.limits (name, value) VALUES ('delegations_without_parent_per_main_per_hour', 20) ON CONFLICT (name) DO NOTHING;

CREATE FUNCTION hq.tasks_owner_gate_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.owner_gate IS NOT NULL AND NEW.state <> 'proposed' THEN
      RAISE EXCEPTION 'an owner-gated task starts proposed' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.owner_gate, NEW.origin_tenant_id, NEW.origin_task_id) IS DISTINCT FROM (OLD.owner_gate, OLD.origin_tenant_id, OLD.origin_task_id) THEN
    RAISE EXCEPTION 'the owner gate of a task is immutable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF OLD.owner_gate IS NOT NULL AND OLD.state = 'proposed' AND NOT hq.is_owner()
     AND (NEW.state IS DISTINCT FROM OLD.state OR NEW.assignee IS DISTINCT FROM OLD.assignee) THEN
    RAISE EXCEPTION 'only the owner accepts a cross-tenant delegation' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER tasks_owner_gate_guard BEFORE INSERT OR UPDATE ON hq.tasks FOR EACH ROW EXECUTE FUNCTION hq.tasks_owner_gate_guard();

REVOKE ALL ON FUNCTION hq.tasks_owner_gate_guard() FROM PUBLIC;
