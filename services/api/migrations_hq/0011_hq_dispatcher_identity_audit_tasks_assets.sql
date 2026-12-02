-- HQ track 0011 (Phase 4, professional qualification): the dispatcher's own service identity (M9), BASHT's administrative
-- tasking of the oversight agents without touching their independence, and the visual identity asset registry (track V2).
-- Additive, HQ track only: 0001..0010 are applied files and are never edited. Same hardening as before: functions pin
-- search_path = pg_catalog, pg_temp and schema-qualify every relation; identity comes only from the verified principal settings.

-- ── M9: the dispatcher principal ────────────────────────────────────────────────────────────────────────────────────────
-- Until now the wake-up sweep ran as the OWNER principal (the BFF signature), i.e. with every owner power (decisions, holds,
-- grants, quota resets, ...). From now on it is hq.principal = 'dispatcher', set by app/hq/db.py only after an HMAC signature
-- with its own key (HQ_DISPATCHER_SECRET) on its single route. In SQL it has exactly these powers:
--   * read the dispatch queue, the tasks that have a dispatch, and the agent registry (no other tenant data: agent_can_access
--     is false for it, so tenants / grants / effects / knowledge / approvals stay invisible);
--   * run the wake-up gates (hq.preflight) only for an agent / task that has a dispatch row;
--   * bind a hook:hq: session only to a task that has a PENDING dispatch to exactly that agent;
--   * update the status columns of a dispatch (column grants from 0010) and append audit rows (hq.audit_append).
-- It cannot create, assign, transition or cancel a task, decide anything, place or lift holds, or change quota state.
CREATE FUNCTION hq.is_dispatcher() RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT coalesce(pg_catalog.current_setting('hq.principal', true) = 'dispatcher', false) $$;

CREATE FUNCTION hq.dispatcher_may(p_agent text, p_tenant text, p_task uuid, p_pending_only boolean) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_dispatcher() AND EXISTS (
    SELECT 1 FROM hq.task_dispatches d
     WHERE d.tenant_id = p_tenant AND d.task_id = p_task AND d.agent_id = p_agent
       AND (NOT p_pending_only OR d.status = 'pending'))
$$;

CREATE POLICY task_dispatches_dispatcher_read ON hq.task_dispatches FOR SELECT TO safwan_app USING (hq.is_dispatcher());
CREATE POLICY task_dispatches_dispatcher_update ON hq.task_dispatches FOR UPDATE TO safwan_app
  USING (hq.is_dispatcher()) WITH CHECK (hq.is_dispatcher());
-- review M3: a non-owner (the dispatcher) only ADVANCES a pending row: never revives a finished one, never lowers attempts, and sets
-- a session key only when it marks the row woken. The owner keeps full control (manual retry / cancel).
CREATE FUNCTION hq.task_dispatches_update_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF hq.is_owner() THEN RETURN NEW; END IF;
  IF OLD.status <> 'pending' THEN
    RAISE EXCEPTION 'only a pending dispatch can change' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.attempts < OLD.attempts THEN
    RAISE EXCEPTION 'dispatch attempts never decrease' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.session_key IS DISTINCT FROM OLD.session_key AND NEW.status <> 'woken' THEN
    RAISE EXCEPTION 'a session key is recorded only with the wake-up' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER task_dispatches_update_guard BEFORE UPDATE ON hq.task_dispatches FOR EACH ROW
  EXECUTE FUNCTION hq.task_dispatches_update_guard();

CREATE POLICY tasks_dispatcher_read ON hq.tasks FOR SELECT TO safwan_app
  USING (hq.is_dispatcher() AND EXISTS (SELECT 1 FROM hq.task_dispatches d
                                         WHERE d.tenant_id = tasks.tenant_id AND d.task_id = tasks.task_id));
CREATE POLICY agents_dispatcher_read ON hq.agents FOR SELECT TO safwan_app USING (hq.is_dispatcher());
CREATE POLICY session_bindings_dispatcher_read ON hq.session_bindings FOR SELECT TO safwan_app       -- only its own bindings
  USING (hq.is_dispatcher() AND bound_by = 'dispatcher');

-- bound_by records who bound the session: the owner (manual / legacy) or the dispatcher
ALTER TABLE hq.session_bindings DROP CONSTRAINT session_bindings_bound_by_check;
ALTER TABLE hq.session_bindings ADD CONSTRAINT session_bindings_bound_by_check CHECK (bound_by ~ '^(owner|dispatcher$)');

CREATE OR REPLACE FUNCTION hq.bind_session(p_agent text, p_session_key text, p_tenant text, p_task uuid, p_ttl_seconds integer)
RETURNS TABLE (binding_id uuid, created boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_key  text := hq.logical_hook_key(p_agent, p_session_key);
  v_gw   text;
  v_ttl  integer := coalesce(p_ttl_seconds, 3600);
  v_task record;
  v_live hq.session_bindings%ROWTYPE;
  v_id   uuid;
  v_by   text;
BEGIN
  IF hq.is_owner() THEN
    v_by := 'owner:' || coalesce(pg_catalog.current_setting('hq.owner_ref', true), '');
  ELSIF hq.dispatcher_may(p_agent, p_tenant, p_task, true) THEN
    v_by := 'dispatcher';
  ELSE
    RAISE EXCEPTION 'only the control plane (owner, or the dispatcher for a pending dispatch) binds sessions'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_key IS NULL THEN
    RAISE EXCEPTION 'session key must be hook:hq:<id>' USING ERRCODE = 'HQ422';
  END IF;
  IF v_ttl < 60 OR v_ttl > 86400 THEN
    RAISE EXCEPTION 'binding ttl must be between 60 s and 24 h' USING ERRCODE = 'HQ422';
  END IF;
  SELECT a.trust_domain INTO v_gw FROM hq.agents a WHERE a.agent_id = p_agent;
  IF v_gw IS NULL THEN
    RAISE EXCEPTION 'agent has no gateway' USING ERRCODE = 'HQ422';
  END IF;
  SELECT t.assignee, t.state INTO v_task FROM hq.tasks t WHERE t.tenant_id = p_tenant AND t.task_id = p_task;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'task not found in tenant' USING ERRCODE = 'HQ404';
  END IF;
  IF v_task.assignee IS DISTINCT FROM p_agent THEN
    RAISE EXCEPTION 'task is not assigned to the agent' USING ERRCODE = 'HQ409';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM hq.agent_tenant_access x WHERE x.agent_id = p_agent AND x.tenant_id = p_tenant) THEN
    RAISE EXCEPTION 'agent has no access to the tenant' USING ERRCODE = 'HQ403';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(726202404, pg_catalog.hashtext(p_agent || '|' || v_key));
  SELECT * INTO v_live FROM hq.session_bindings s
   WHERE s.agent_id = p_agent AND s.session_key = v_key AND s.superseded_at IS NULL AND s.revoked_at IS NULL;
  IF FOUND THEN
    IF v_live.expires_at > pg_catalog.now() THEN
      IF v_live.tenant_id = p_tenant AND v_live.task_id = p_task THEN
        RETURN QUERY SELECT v_live.binding_id, false;   -- idempotent re-wake for the same task
        RETURN;
      END IF;
      RAISE EXCEPTION 'session already bound to another task' USING ERRCODE = 'HQ409';
    END IF;
    UPDATE hq.session_bindings s SET superseded_at = pg_catalog.now() WHERE s.binding_id = v_live.binding_id;
  END IF;
  INSERT INTO hq.session_bindings (tenant_id, task_id, agent_id, gateway, session_key, bound_by, expires_at)
  VALUES (p_tenant, p_task, p_agent, v_gw, v_key, v_by, pg_catalog.now() + pg_catalog.make_interval(secs => v_ttl::double precision))
  RETURNING session_bindings.binding_id INTO v_id;
  RETURN QUERY SELECT v_id, true;
END
$$;

-- preflight: unchanged except that the dispatcher may run it for an agent / task that has a dispatch row, and the guard is now
-- NULL-safe (a principal without an agent no longer passes it)
CREATE OR REPLACE FUNCTION hq.preflight(p_agent text, p_tenant text, p_task uuid) RETURNS text[]
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  reasons text[] := '{}';
  v_ready text;
BEGIN
  -- coalesce: in 0001 a principal without an agent (the broker) made the comparison NULL and the guard passed (P4 fix)
  IF NOT coalesce(hq.is_owner() OR hq.current_agent() = p_agent OR hq.dispatcher_may(p_agent, p_tenant, p_task, false), false) THEN
    RAISE EXCEPTION 'preflight for another agent' USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM hq.sweep_expired_holds();
  SELECT a.readiness INTO v_ready FROM hq.agents a WHERE a.agent_id = p_agent;
  IF v_ready IS NULL THEN
    RETURN ARRAY['unknown_agent'];
  END IF;
  IF v_ready IN ('target', 'paused') THEN
    reasons := reasons || ('agent_' || v_ready);
  END IF;
  IF p_tenant IS NOT NULL AND NOT EXISTS (SELECT 1 FROM hq.agent_tenant_access x WHERE x.agent_id = p_agent AND x.tenant_id = p_tenant) THEN
    reasons := reasons || 'tenant_forbidden'::text;
  END IF;
  IF EXISTS (SELECT 1 FROM hq.kill_switch k WHERE k.active AND k.scope = '*') THEN
    reasons := reasons || 'kill_switch_global'::text;
  END IF;
  IF EXISTS (SELECT 1 FROM hq.kill_switch k WHERE k.active AND k.scope = 'agent:' || p_agent) THEN
    reasons := reasons || 'kill_switch_agent'::text;
  END IF;
  IF p_tenant IS NOT NULL AND EXISTS (SELECT 1 FROM hq.kill_switch k WHERE k.active AND k.scope = 'tenant:' || p_tenant) THEN
    reasons := reasons || 'kill_switch_tenant'::text;
  END IF;
  IF EXISTS (SELECT 1 FROM hq.oversight_holds h
              WHERE h.lifted_at IS NULL AND h.expires_at > pg_catalog.now()
                AND ((h.scope_kind = 'agent' AND h.agent_id = p_agent)
                  OR (h.scope_kind = 'tenant' AND h.tenant_id = p_tenant)
                  OR (h.scope_kind = 'task' AND h.tenant_id = p_tenant AND h.task_id = p_task))) THEN
    reasons := reasons || 'oversight_hold'::text;
  END IF;
  IF EXISTS (SELECT 1 FROM hq.budget_status(p_agent) s WHERE s.spent_usd >= s.cap_usd) THEN
    reasons := reasons || 'budget_exhausted'::text;
  END IF;
  RETURN reasons;
END
$$;

-- ── BASHT's administrative authority over the oversight agents: audit_request ──────────────────────────────────────────
-- BASHT (main, TD-A coordinator) may ASSIGN an audit / inspection to miyar or haseen (the owner may too). The assignment is
-- administrative only; the judgment stays independent:
--   * kind audit_request, assignee miyar / haseen only, created `assigned` with a brief, woken by the dispatcher like any task;
--   * once created, ONLY its assignee (or the owner) moves its state or changes its assignee: main cannot cancel, close,
--     reassign, block or reopen it (DB trigger below + app/hq/store.py transition_task);
--   * the result is an append-only task report (0010) that main reads but cannot edit; findings still go to the owner through
--     the overseer's own raise_finding / holds path, which main never sees as a gate;
--   * an audit_request never carries execution powers (overseers stay TD-B: no effects, grants or approvals).
ALTER TABLE hq.tasks DROP CONSTRAINT tasks_kind_check;
ALTER TABLE hq.tasks ADD CONSTRAINT tasks_kind_check
  CHECK (kind IN ('work', 'evidence_request', 'remediation_request', 'audit_request'));
ALTER TABLE hq.tasks ADD CONSTRAINT tasks_audit_request_assignee
  CHECK (kind <> 'audit_request' OR (assignee IS NOT NULL AND assignee IN ('miyar', 'haseen')));

DROP POLICY tasks_insert ON hq.tasks;
CREATE POLICY tasks_insert ON hq.tasks FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND NOT hq.is_dispatcher() AND (
                hq.is_owner()
             OR (NOT hq.is_overseer() AND kind = 'work' AND hq.agent_can_access(tenant_id, 'draft'))
             OR (hq.current_agent() = 'main' AND hq.current_gateway() = 'TD-A' AND kind = 'audit_request'
                 AND state = 'assigned' AND assignee IN ('miyar', 'haseen') AND hq.agent_can_access(tenant_id, 'draft'))
             OR (hq.is_overseer() AND kind IN ('evidence_request', 'remediation_request') AND state = 'proposed'
                 AND hq.agent_can_access(tenant_id, 'read'))));

-- the overseer works its own audit task with read access to the tenant (tasks_update needs draft)
CREATE POLICY tasks_overseer_audit_update ON hq.tasks FOR UPDATE TO safwan_app
  USING (hq.is_overseer() AND kind = 'audit_request' AND assignee = hq.current_agent() AND hq.agent_can_access(tenant_id, 'read'))
  WITH CHECK (hq.is_overseer() AND kind = 'audit_request' AND assignee = hq.current_agent()
              AND hq.agent_can_access(tenant_id, 'read'));

CREATE FUNCTION hq.tasks_audit_independence_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.kind IS DISTINCT FROM OLD.kind THEN
    RAISE EXCEPTION 'task kind is immutable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF OLD.kind = 'audit_request' AND NOT hq.is_owner() THEN
    -- review L: nobody but the assigned overseer touches the row at all (effect_status included)
    IF OLD.assignee IS DISTINCT FROM hq.current_agent() AND NEW IS DISTINCT FROM OLD THEN
      RAISE EXCEPTION 'only the assigned overseer (or the owner) changes an audit request' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.assignee IS DISTINCT FROM OLD.assignee THEN
      RAISE EXCEPTION 'only the owner reassigns an audit request' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state AND OLD.assignee IS DISTINCT FROM hq.current_agent() THEN
      RAISE EXCEPTION 'only the assigned overseer (or the owner) moves an audit request' USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER tasks_audit_independence_guard BEFORE UPDATE ON hq.tasks FOR EACH ROW EXECUTE FUNCTION hq.tasks_audit_independence_guard();

-- dispatches carry the task's kind; BASHT may dispatch to an overseer ONLY an audit_request
ALTER TABLE hq.task_dispatches ADD COLUMN kind text NOT NULL DEFAULT 'work' CHECK (kind IN ('work', 'audit_request'));
ALTER TABLE hq.task_dispatches DROP CONSTRAINT task_dispatches_check;
ALTER TABLE hq.task_dispatches ADD CONSTRAINT task_dispatches_delegable CHECK (
      agent_id <> 'main'
  AND (agent_id NOT IN ('miyar', 'haseen') OR requested_by = 'owner' OR kind = 'audit_request')
  AND (kind <> 'audit_request' OR agent_id IN ('miyar', 'haseen')));

CREATE FUNCTION hq.task_dispatches_kind_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE v_kind text;
BEGIN
  SELECT t.kind INTO v_kind FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.task_id = NEW.task_id;
  IF v_kind IS NULL OR (v_kind = 'audit_request') <> (NEW.kind = 'audit_request') THEN
    RAISE EXCEPTION 'dispatch kind must match the task kind' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER task_dispatches_kind_guard BEFORE INSERT ON hq.task_dispatches FOR EACH ROW
  EXECUTE FUNCTION hq.task_dispatches_kind_guard();

-- ── V2: visual identity asset registry ──────────────────────────────────────────────────────────────────────────────
-- The approved, versioned brand assets of a tenant (logo, wordmark, palette, ...) with their sha256 and protected regions, so the
-- visual quality gate checks a deliverable against the APPROVED version and never against whatever file is lying around.
--   * TD-A agents with draft access (ibdaa, rawaj, main) PROPOSE; only the OWNER approves or retires (status changes);
--   * content columns are immutable: a change is a new version;
--   * at most one approved version per (tenant, name);
--   * the broker reads approved rows only, for the tenant of the agent it executes for (hq.visual_assets_for_gate).
CREATE TABLE hq.visual_assets (
  tenant_id         text NOT NULL REFERENCES hq.tenants(tenant_id),
  asset_id          uuid NOT NULL DEFAULT gen_random_uuid(),
  name              text NOT NULL CHECK (name ~ '^[a-z0-9][a-z0-9_.-]{1,63}$'),
  version           integer NOT NULL CHECK (version BETWEEN 1 AND 10000),
  kind              text NOT NULL CHECK (kind IN ('logo', 'wordmark', 'icon', 'palette', 'typography', 'template', 'pattern',
                                                  'photo', 'other')),
  sha256            text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  media_type        text NOT NULL CHECK (media_type ~ '^(image|application|font)/[a-z0-9.+-]{1,60}$'),
  storage_ref       text NOT NULL CHECK (storage_ref ~ '^[A-Za-z0-9][A-Za-z0-9_./-]{0,255}$' AND storage_ref !~ '(^|/)\.\.(/|$)'),
  protected_regions jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(protected_regions) = 'array'
                                                              AND jsonb_array_length(protected_regions) <= 20),
  rules             jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(rules) = 'object' AND pg_column_size(rules) <= 8192),
  status            text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'approved', 'retired', 'rejected')),
  proposed_by       text NOT NULL CHECK (proposed_by ~ '^(owner|agent:[a-z][a-z0-9_-]{1,31})$'),
  decided_by        text CHECK (decided_by IS NULL OR decided_by ~ '^owner'),
  decided_at        timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, asset_id),
  UNIQUE (tenant_id, name, version),
  CHECK ((status = 'proposed') = (decided_at IS NULL))
);
CREATE UNIQUE INDEX visual_assets_one_approved ON hq.visual_assets (tenant_id, name) WHERE status = 'approved';

CREATE FUNCTION hq.visual_assets_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'visual assets are never deleted (retire them)' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.status <> 'proposed' OR NEW.decided_by IS NOT NULL THEN
      RAISE EXCEPTION 'a visual asset starts proposed' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.tenant_id, NEW.asset_id, NEW.name, NEW.version, NEW.kind, NEW.sha256, NEW.media_type, NEW.storage_ref,
      NEW.protected_regions, NEW.rules, NEW.proposed_by, NEW.created_at)
     IS DISTINCT FROM
     (OLD.tenant_id, OLD.asset_id, OLD.name, OLD.version, OLD.kind, OLD.sha256, OLD.media_type, OLD.storage_ref,
      OLD.protected_regions, OLD.rules, OLD.proposed_by, OLD.created_at) THEN
    RAISE EXCEPTION 'visual asset content is immutable (propose a new version)' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the owner decides visual assets' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT ((OLD.status, NEW.status) IN (('proposed', 'approved'), ('proposed', 'rejected'), ('approved', 'retired'))) THEN
    RAISE EXCEPTION 'illegal visual asset transition % -> %', OLD.status, NEW.status USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER visual_assets_guard BEFORE INSERT OR UPDATE OR DELETE ON hq.visual_assets FOR EACH ROW
  EXECUTE FUNCTION hq.visual_assets_guard();
CREATE TRIGGER visual_assets_no_truncate BEFORE TRUNCATE ON hq.visual_assets FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

ALTER TABLE hq.visual_assets ENABLE ROW LEVEL SECURITY;
CREATE POLICY visual_assets_read ON hq.visual_assets FOR SELECT TO safwan_app USING (hq.agent_can_access(tenant_id, 'read'));
CREATE POLICY visual_assets_insert ON hq.visual_assets FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND NOT hq.is_dispatcher() AND NOT hq.is_overseer() AND (
                hq.is_owner() OR (hq.current_gateway() = 'TD-A' AND proposed_by = 'agent:' || hq.current_agent()
                                  AND hq.agent_can_access(tenant_id, 'draft'))));
CREATE POLICY visual_assets_owner_update ON hq.visual_assets FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

-- the gate's read path: approved assets only, for the owner, an agent with read access, or the broker acting for such an agent
CREATE FUNCTION hq.visual_assets_for_gate(p_tenant text)
RETURNS TABLE (asset_id uuid, name text, version integer, kind text, sha256 text, media_type text, storage_ref text,
               protected_regions jsonb, rules jsonb)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE v_agent text := nullif(pg_catalog.current_setting('hq.agent_id', true), '');
BEGIN
  IF NOT (hq.is_owner()
          OR ((hq.current_agent() IS NOT NULL OR hq.is_broker())
              AND EXISTS (SELECT 1 FROM hq.agent_tenant_access x WHERE x.agent_id = v_agent AND x.tenant_id = p_tenant))) THEN
    RAISE EXCEPTION 'no access to the tenant' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY SELECT v.asset_id, v.name, v.version, v.kind, v.sha256, v.media_type, v.storage_ref, v.protected_regions, v.rules
                 FROM hq.visual_assets v WHERE v.tenant_id = p_tenant AND v.status = 'approved' ORDER BY v.name;
END
$$;

GRANT SELECT, INSERT ON hq.visual_assets TO safwan_app;
GRANT UPDATE (status, decided_by, decided_at) ON hq.visual_assets TO safwan_app;

REVOKE ALL ON FUNCTION hq.task_dispatches_update_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION hq.is_dispatcher(), hq.dispatcher_may(text, text, uuid, boolean), hq.tasks_audit_independence_guard(),
  hq.task_dispatches_kind_guard(), hq.visual_assets_guard(), hq.visual_assets_for_gate(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.is_dispatcher(), hq.dispatcher_may(text, text, uuid, boolean), hq.visual_assets_for_gate(text)
  TO safwan_app;
