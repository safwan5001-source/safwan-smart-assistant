-- HQ track 0015 (owner decision 2026-12-02): NO general, unrestricted cross-tenant permission. Cross-tenant auditing exists only as
-- the specific-scope, read-only, revocable oversight_read_grant of 0014 (POST /audit/oversight-read).
-- 0003 added `hq.oversight_scopes.all_tenants` (seeded OFF): one flag that made every audit / alert / hold / gateway-event read of an
-- overseer cross-tenant. It is removed: hq.oversight_can_see() again answers only for the owner, and for an overseer on tenant-less
-- rows and on tenants it has READ access to; the table and its POST /oversight/scope route are gone. /audit/list, /oversight/alerts/
-- list, /oversight/holds/list and /audit/gateway-events all go through that one function, so none of them can return another tenant's
-- events to an overseer any more (tests/test_hq_oversight_read.py, tests/test_hq_r4_regressions.py).
-- Additive for the schema track (0001..0014 are not edited by it; 0013 / 0014 were revised in place in round 4); the function body is replaced (CREATE OR REPLACE keeps the OIDs that the
-- RLS policies reference) and the table dropped.
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role; restores the 0003 state INCLUDING the all_tenants switch, seeded OFF)
--   CREATE TABLE hq.oversight_scopes (agent_id text PRIMARY KEY REFERENCES hq.agents(agent_id) CHECK (agent_id IN ('miyar', 'haseen')),
--     all_tenants boolean NOT NULL DEFAULT false, updated_by text NOT NULL CHECK (updated_by = 'seed' OR updated_by ~ '^owner'),
--     updated_at timestamptz NOT NULL DEFAULT now());
--   INSERT INTO hq.oversight_scopes (agent_id, all_tenants, updated_by) VALUES ('miyar', false, 'seed'), ('haseen', false, 'seed');
--   ALTER TABLE hq.oversight_scopes ENABLE ROW LEVEL SECURITY;
--   CREATE POLICY oversight_scopes_read ON hq.oversight_scopes FOR SELECT TO safwan_app USING (hq.is_owner() OR (hq.is_overseer() AND agent_id = hq.current_agent()));
--   CREATE POLICY oversight_scopes_owner_update ON hq.oversight_scopes FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());
--   GRANT SELECT ON hq.oversight_scopes TO safwan_app;
--   GRANT UPDATE (all_tenants, updated_by, updated_at) ON hq.oversight_scopes TO safwan_app;
--   CREATE OR REPLACE FUNCTION hq.oversight_can_see(p_tenant text) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
--     AS $f$ SELECT hq.is_owner() OR (hq.is_overseer() AND (p_tenant IS NULL OR hq.agent_can_access(p_tenant, 'read')
--          OR EXISTS (SELECT 1 FROM hq.oversight_scopes s WHERE s.agent_id = hq.current_agent() AND s.all_tenants))) $f$;
--   DELETE FROM hq.schema_migrations WHERE version = '0015';
-- ROLLBACK-END

CREATE OR REPLACE FUNCTION hq.oversight_can_see(p_tenant text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_owner() OR (hq.is_overseer() AND (p_tenant IS NULL OR hq.agent_can_access(p_tenant, 'read')))
$$;

DROP TABLE hq.oversight_scopes;
