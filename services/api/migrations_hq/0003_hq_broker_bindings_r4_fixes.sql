-- HQ track 0003 (R1.2 fix round for the independent review R4: H2, H3, H4, M3, M4, M5, M8, L5, L6).
-- Additive, HQ track only: 0001 and 0002 are applied files and are never edited; this file replaces function bodies
-- (CREATE OR REPLACE keeps the OIDs that policies and triggers reference), swaps two CHECK constraints and four read policies,
-- and adds columns / tables. Same hardening as before: SECURITY DEFINER functions pin search_path = pg_catalog, pg_temp and
-- schema-qualify every relation; identity always comes from the verified principal settings (hq.principal / hq.agent_id /
-- hq.gateway), never from function arguments.

-- ── M8: a fourth principal, BROKER (the executor of external effects) ─────────────────────────────────────────────────
-- app/hq/db.py sets hq.principal = 'broker', hq.agent_id = the TD-A agent the broker executes for, hq.gateway = 'TD-A'.
-- current_agent() / current_gateway() now also answer for the broker, so RLS gives the broker exactly the acted-for agent's
-- rows; what the broker may CALL is limited by the API allowlist (app/hq/router.py BROKER_ROUTES), and what only the broker may
-- WRITE (effect outcomes) is enforced below in effects_guard. The broker is never an overseer (is_overseer requires TD-B).
CREATE FUNCTION hq.is_broker() RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT coalesce(pg_catalog.current_setting('hq.principal', true) = 'broker', false) $$;

CREATE OR REPLACE FUNCTION hq.current_agent() RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT CASE WHEN pg_catalog.current_setting('hq.principal', true) IN ('agent', 'broker')
              THEN nullif(pg_catalog.current_setting('hq.agent_id', true), '') END
$$;

CREATE OR REPLACE FUNCTION hq.current_gateway() RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT CASE WHEN pg_catalog.current_setting('hq.principal', true) = 'agent'
              THEN nullif(pg_catalog.current_setting('hq.gateway', true), '')
              WHEN pg_catalog.current_setting('hq.principal', true) = 'broker'
                   AND pg_catalog.current_setting('hq.gateway', true) = 'TD-A' THEN 'TD-A' END
$$;

-- ── H4: in_flight state, action class, one unresolved effect per (tenant, task, action class) ──────────────────────────
ALTER TABLE hq.effects DROP CONSTRAINT effects_state_check;
ALTER TABLE hq.effects ADD CONSTRAINT effects_state_check
  CHECK (state IN ('pending', 'in_flight', 'confirmed', 'unknown', 'failed', 'not_found'));
ALTER TABLE hq.tasks DROP CONSTRAINT tasks_effect_status_check;
ALTER TABLE hq.tasks ADD CONSTRAINT tasks_effect_status_check
  CHECK (effect_status IN ('pending', 'in_flight', 'confirmed', 'unknown', 'failed', 'not_found'));

ALTER TABLE hq.effects ADD COLUMN action_class text;
-- backfill (the prototype was never deployed; this keeps the migration safe on a database that has rows anyway): the class
-- is the step; rows that would collide in the new unresolved-per-class index get a distinct legacy class
UPDATE hq.effects e SET action_class = CASE WHEN x.rn = 1 THEN e.step ELSE pg_catalog.left(e.step, 60) || ':legacy-' || x.rn END
  FROM (SELECT effect_id, tenant_id, pg_catalog.row_number() OVER (
          PARTITION BY tenant_id, task_id, step, (state IN ('pending', 'unknown')) ORDER BY created_at, effect_id) AS rn
          FROM hq.effects) x
 WHERE x.tenant_id = e.tenant_id AND x.effect_id = e.effect_id;
ALTER TABLE hq.effects ALTER COLUMN action_class SET NOT NULL;
ALTER TABLE hq.effects ADD CONSTRAINT effects_action_class_check CHECK (action_class ~ '^[A-Za-z0-9_.:-]{1,80}$');
-- While an effect of a class is unresolved, no second effect of that class can exist for the task, whatever its payload or
-- step (R4 P2): enforced here under any concurrency, reported by the API as 409 effect_unresolved.
CREATE UNIQUE INDEX effects_one_unresolved_per_class ON hq.effects (tenant_id, task_id, action_class)
  WHERE state IN ('pending', 'in_flight', 'unknown');

-- Transitions and WHO may make them (R4 H4 / P3):
--   pending   -> in_flight | confirmed | failed     broker only (the executor records outcomes)
--   in_flight -> confirmed | failed                 broker only
--   pending | in_flight -> unknown                  anyone allowed to update the row (agent, broker, owner sweep): conservative
--   unknown | failed -> confirmed (found) | not_found   owner only (reconcile)
--   not_found -> pending (attempt + 1)              broker only (retry only after the owner reconciled)
CREATE OR REPLACE FUNCTION hq.effects_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'pending' OR NEW.attempt <> 1 THEN
      RAISE EXCEPTION 'an effect is reserved as pending, attempt 1' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.tenant_id, NEW.effect_id, NEW.idempotency_key, NEW.agent_id, NEW.task_id, NEW.step, NEW.payload_digest,
      NEW.action_class, NEW.approval_request_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.tenant_id, OLD.effect_id, OLD.idempotency_key, OLD.agent_id, OLD.task_id, OLD.step, OLD.payload_digest,
      OLD.action_class, OLD.approval_request_id, OLD.created_at) THEN
    RAISE EXCEPTION 'an effect''s identity is immutable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.state = OLD.state THEN  -- e.g. a lease adjustment: the outcome fields stay exactly as they are
    IF (NEW.attempt, NEW.effect_ref, NEW.reconcile_result, NEW.reconciled_by, NEW.reconciled_at)
       IS DISTINCT FROM (OLD.attempt, OLD.effect_ref, OLD.reconcile_result, OLD.reconciled_by, OLD.reconciled_at) THEN
      RAISE EXCEPTION 'effect outcome fields change only with a state transition' USING ERRCODE = 'check_violation';
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
  END IF;
  IF NOT (
       (OLD.state = 'pending'   AND NEW.state IN ('in_flight', 'confirmed', 'unknown', 'failed'))
    OR (OLD.state = 'in_flight' AND NEW.state IN ('confirmed', 'unknown', 'failed'))
    OR (OLD.state IN ('unknown', 'failed') AND NEW.state = 'confirmed' AND NEW.reconcile_result = 'found' AND NEW.reconciled_by IS NOT NULL)
    OR (OLD.state IN ('unknown', 'failed') AND NEW.state = 'not_found' AND NEW.reconcile_result = 'not_found' AND NEW.reconciled_by IS NOT NULL)
    OR (OLD.state = 'not_found' AND NEW.state = 'pending' AND NEW.attempt = OLD.attempt + 1)) THEN
    RAISE EXCEPTION 'illegal effect transition % -> %', OLD.state, NEW.state USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.state IN ('unknown', 'failed') AND NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the reconciler (owner) resolves an unknown or failed effect' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.reconciled_by IS DISTINCT FROM OLD.reconciled_by AND NEW.reconciled_by IS NOT NULL AND NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the reconciler (owner) reconciles an effect' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF OLD.state IN ('pending', 'in_flight', 'not_found') AND NEW.state IN ('in_flight', 'confirmed', 'failed', 'pending')
     AND NOT hq.is_broker() THEN
    RAISE EXCEPTION 'effect outcomes are recorded by the broker (executor) only' USING ERRCODE = 'insufficient_privilege';
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END
$$;

-- ── H2: budgets enforce executor-recorded usage only; gateway-recorded usage (recorded_by agent:*) is advisory ──────────
CREATE OR REPLACE FUNCTION hq.budget_status(p_agent text) RETURNS TABLE (scope_kind text, agent_id text, period text, cap_usd numeric, spent_usd numeric)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
BEGIN
  IF NOT (hq.is_owner() OR hq.current_agent() = p_agent) THEN
    RAISE EXCEPTION 'budget status of another agent' USING ERRCODE = 'insufficient_privilege';
  END IF;
  -- periods are UTC calendar days / months; only owner- or broker-recorded samples count (a gateway can be forged or omit)
  RETURN QUERY
  SELECT b.scope_kind, b.agent_id, b.period, b.cap_usd::numeric,
         coalesce((SELECT sum(u.cost_usd) FROM hq.usage_samples u
                    WHERE (b.scope_kind = 'global' OR u.agent_id = b.agent_id)
                      AND u.recorded_by !~ '^agent:'
                      AND u.at >= pg_catalog.date_trunc(b.period, pg_catalog.now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'), 0)::numeric
    FROM hq.budgets b
   WHERE b.scope_kind = 'global' OR b.agent_id = p_agent
   ORDER BY b.scope_kind, b.period;
END
$$;

-- ── M4: overseers see findings / audit / holds / gateway events only for tenants they can read (plus tenant-less rows),
--        unless the owner grants an explicit all-tenants oversight scope (seeded OFF) ───────────────────────────────────
CREATE TABLE hq.oversight_scopes (
  agent_id    text PRIMARY KEY REFERENCES hq.agents(agent_id) CHECK (agent_id IN ('miyar', 'haseen')),
  all_tenants boolean NOT NULL DEFAULT false,
  updated_by  text NOT NULL CHECK (updated_by = 'seed' OR updated_by ~ '^owner'),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
INSERT INTO hq.oversight_scopes (agent_id, all_tenants, updated_by) VALUES ('miyar', false, 'seed'), ('haseen', false, 'seed');
ALTER TABLE hq.oversight_scopes ENABLE ROW LEVEL SECURITY;
CREATE POLICY oversight_scopes_read ON hq.oversight_scopes FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_overseer() AND agent_id = hq.current_agent()));
CREATE POLICY oversight_scopes_owner_update ON hq.oversight_scopes FOR UPDATE TO safwan_app
  USING (hq.is_owner()) WITH CHECK (hq.is_owner());
GRANT SELECT ON hq.oversight_scopes TO safwan_app;
GRANT UPDATE (all_tenants, updated_by, updated_at) ON hq.oversight_scopes TO safwan_app;

CREATE FUNCTION hq.oversight_can_see(p_tenant text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_owner() OR (hq.is_overseer() AND (
           p_tenant IS NULL
        OR hq.agent_can_access(p_tenant, 'read')
        OR EXISTS (SELECT 1 FROM hq.oversight_scopes s WHERE s.agent_id = hq.current_agent() AND s.all_tenants)))
$$;

DROP POLICY alerts_read ON hq.oversight_alerts;
CREATE POLICY alerts_read ON hq.oversight_alerts FOR SELECT TO safwan_app USING (hq.oversight_can_see(tenant_id));
DROP POLICY audit_read ON hq.audit_events;
CREATE POLICY audit_read ON hq.audit_events FOR SELECT TO safwan_app USING (hq.oversight_can_see(tenant_id));
DROP POLICY holds_read ON hq.oversight_holds;
CREATE POLICY holds_read ON hq.oversight_holds FOR SELECT TO safwan_app USING (hq.oversight_can_see(tenant_id));
DROP POLICY gateway_events_read ON hq.gateway_tool_events;
CREATE POLICY gateway_events_read ON hq.gateway_tool_events FOR SELECT TO safwan_app USING (hq.oversight_can_see(tenant_id));

-- ── L5: task kinds; overseers may only propose evidence / remediation requests ───────────────────────────────────────
ALTER TABLE hq.tasks ADD COLUMN kind text NOT NULL DEFAULT 'work'
  CHECK (kind IN ('work', 'evidence_request', 'remediation_request'));
DROP POLICY tasks_insert ON hq.tasks;
CREATE POLICY tasks_insert ON hq.tasks FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND (
                (NOT hq.is_overseer() AND hq.agent_can_access(tenant_id, 'draft'))
             OR (hq.is_overseer() AND kind IN ('evidence_request', 'remediation_request') AND state = 'proposed'
                 AND hq.agent_can_access(tenant_id, 'read'))));

-- ── M5: per-agent audit-export quotas, no shared per-gateway quota that one agent can exhaust for the others ─────────────
-- The default per-agent limit is hq.limits.gateway_events_per_agent_per_minute; the owner may set an individual one as
-- gateway_events_per_minute_agent_<agentId>. gateway_events_per_gateway_per_minute is kept as a configuration row but is no
-- longer enforced on the append path. Idempotency (gateway, agent, run_id, tool_call_id) is unchanged. The broker never
-- appends gateway events.
INSERT INTO hq.limits (name, value) VALUES ('broker_events_per_agent_per_minute', 600) ON CONFLICT (name) DO NOTHING;

CREATE OR REPLACE FUNCTION hq.gateway_event_append(p_tool text, p_risk text, p_digest text, p_outcome text, p_run text, p_call text,
                                                   p_skd text, p_binding uuid, p_tenant text, p_task uuid, p_claimed uuid,
                                                   p_duration integer, p_client_at timestamptz) RETURNS TABLE (seq bigint, duplicate boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_agent text := hq.current_agent();
  v_gw    text := hq.current_gateway();
  v_prev  bytea;
  v_seq   bigint;
  v_at    timestamptz := pg_catalog.now();
  v_limit integer;
BEGIN
  IF v_agent IS NULL OR v_gw IS NULL OR hq.is_broker() THEN
    RAISE EXCEPTION 'gateway principals only' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'gateway_event_append requires READ COMMITTED';
  END IF;
  IF p_tenant IS NOT NULL AND NOT hq.agent_can_access(p_tenant, 'read') THEN
    RAISE EXCEPTION 'tenant not accessible' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_binding IS NOT NULL AND NOT EXISTS (SELECT 1 FROM hq.session_bindings b WHERE b.binding_id = p_binding
                                             AND b.agent_id = v_agent AND b.gateway = v_gw) THEN
    RAISE EXCEPTION 'binding of another principal' USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(7262024205);   -- one chain: appends are serialised
  IF p_run IS NOT NULL AND p_call IS NOT NULL THEN
    SELECT e.seq INTO v_seq FROM hq.gateway_tool_events e
     WHERE e.gateway = v_gw AND e.agent_id = v_agent AND e.run_id = p_run AND e.tool_call_id = p_call;
    IF FOUND THEN
      RETURN QUERY SELECT v_seq, true;
      RETURN;
    END IF;
  END IF;
  v_limit := coalesce(
    (SELECT l.value FROM hq.limits l WHERE l.name = 'gateway_events_per_minute_agent_' || pg_catalog.replace(v_agent, '-', '_')),
    (SELECT l.value FROM hq.limits l WHERE l.name = 'gateway_events_per_agent_per_minute'), 300);
  IF (SELECT count(*) FROM hq.gateway_tool_events e
       WHERE e.gateway = v_gw AND e.agent_id = v_agent AND e.at > v_at - interval '1 minute') >= v_limit THEN
    RAISE EXCEPTION 'gateway audit rate limit' USING ERRCODE = 'HQ429';
  END IF;
  SELECT e.hash INTO v_prev FROM hq.gateway_tool_events e ORDER BY e.seq DESC LIMIT 1;
  v_seq := pg_catalog.nextval(pg_catalog.pg_get_serial_sequence('hq.gateway_tool_events', 'seq')::regclass);
  INSERT INTO hq.gateway_tool_events (seq, at, client_at, gateway, agent_id, tool, risk, params_digest, outcome, run_id,
                                      tool_call_id, session_key_digest, binding_id, tenant_id, task_id, claimed_task_id, duration_ms,
                                      prev_hash, hash)
  OVERRIDING SYSTEM VALUE
  VALUES (v_seq, v_at, p_client_at, v_gw, v_agent, p_tool, p_risk, p_digest, p_outcome, p_run, p_call, p_skd, p_binding, p_tenant,
          p_task, p_claimed, p_duration, v_prev,
          hq.gateway_event_row_hash(v_prev, v_seq, v_at, p_client_at, v_gw, v_agent, p_tool, p_risk, p_digest, p_outcome, p_run,
                                    p_call, p_skd, p_binding, p_tenant, p_task, p_claimed, p_duration));
  RETURN QUERY SELECT v_seq, false;
END
$$;

-- ── M8: the broker's own audit events (hash-chained audit trail, actor 'broker'), rate-limited per acted-for agent ──────
CREATE INDEX audit_events_by_actor_agent_time ON hq.audit_events (actor, agent_id, at);

CREATE FUNCTION hq.broker_event_append(p_event text, p_outcome text, p_tenant text, p_task uuid, p_effect uuid, p_digest text,
                                       p_risk text) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_agent text := hq.current_agent();
  v_limit integer;
BEGIN
  IF NOT hq.is_broker() OR v_agent IS NULL THEN
    RAISE EXCEPTION 'broker principal only' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_event !~ '^[a-z][a-z0-9_.]{1,40}$' OR p_outcome !~ '^[a-z][a-z0-9_:-]{0,59}$'
     OR (p_risk IS NOT NULL AND p_risk !~ '^[a-z][a-z0-9_()-]{0,39}$')
     OR (p_digest IS NOT NULL AND p_digest !~ '^[0-9a-f]{64}$') THEN
    RAISE EXCEPTION 'malformed broker event' USING ERRCODE = 'HQ422';
  END IF;
  IF p_tenant IS NOT NULL AND NOT hq.agent_can_access(p_tenant, 'read') THEN
    RAISE EXCEPTION 'tenant not accessible' USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(726202406, pg_catalog.hashtext(v_agent));
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'broker_events_per_agent_per_minute'), 600);
  IF (SELECT count(*) FROM hq.audit_events a WHERE a.actor = 'broker' AND a.agent_id = v_agent
         AND a.at > pg_catalog.now() - interval '1 minute' AND a.action LIKE 'broker.%') >= v_limit THEN
    RAISE EXCEPTION 'broker audit rate limit' USING ERRCODE = 'HQ429';
  END IF;
  RETURN hq.audit_append('broker', 'BROKER', v_agent, p_tenant, p_task, 'broker.' || p_event, p_risk, p_digest, p_outcome,
                         p_effect, '{}'::jsonb);
END
$$;

-- ── L6: chain heads for external anchoring (owner only; content-free) ──────────────────────────────────────────────────
CREATE FUNCTION hq.chain_heads() RETURNS TABLE (chain text, rows_count bigint, head_seq bigint, head_hash text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
BEGIN
  IF NOT hq.is_owner() THEN
    RAISE EXCEPTION 'chain heads are for the owner' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY
    SELECT 'audit_events'::text, (SELECT count(*) FROM hq.audit_events),
           (SELECT max(a.seq) FROM hq.audit_events a),
           (SELECT pg_catalog.encode(a.hash, 'hex') FROM hq.audit_events a ORDER BY a.seq DESC LIMIT 1)
    UNION ALL
    SELECT 'oversight_alerts'::text, (SELECT count(*) FROM hq.oversight_alerts),
           (SELECT max(a.seq) FROM hq.oversight_alerts a),
           (SELECT pg_catalog.encode(a.hash, 'hex') FROM hq.oversight_alerts a ORDER BY a.seq DESC LIMIT 1)
    UNION ALL
    SELECT 'gateway_tool_events'::text, (SELECT count(*) FROM hq.gateway_tool_events),
           (SELECT max(e.seq) FROM hq.gateway_tool_events e),
           (SELECT pg_catalog.encode(e.hash, 'hex') FROM hq.gateway_tool_events e ORDER BY e.seq DESC LIMIT 1);
END
$$;

CREATE FUNCTION hq.chain_hash_at(p_chain text, p_seq bigint) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NOT hq.is_owner() THEN
    RAISE EXCEPTION 'chain anchors are for the owner' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_chain = 'audit_events' THEN
    RETURN (SELECT pg_catalog.encode(a.hash, 'hex') FROM hq.audit_events a WHERE a.seq = p_seq);
  ELSIF p_chain = 'oversight_alerts' THEN
    RETURN (SELECT pg_catalog.encode(a.hash, 'hex') FROM hq.oversight_alerts a WHERE a.seq = p_seq);
  ELSIF p_chain = 'gateway_tool_events' THEN
    RETURN (SELECT pg_catalog.encode(e.hash, 'hex') FROM hq.gateway_tool_events e WHERE e.seq = p_seq);
  END IF;
  RAISE EXCEPTION 'unknown chain' USING ERRCODE = 'HQ422';
END
$$;

REVOKE ALL ON FUNCTION hq.is_broker(), hq.oversight_can_see(text),
  hq.broker_event_append(text, text, text, uuid, uuid, text, text), hq.chain_heads(), hq.chain_hash_at(text, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.is_broker(), hq.oversight_can_see(text),
  hq.broker_event_append(text, text, text, uuid, uuid, text, text), hq.chain_heads(), hq.chain_hash_at(text, bigint) TO safwan_app;
