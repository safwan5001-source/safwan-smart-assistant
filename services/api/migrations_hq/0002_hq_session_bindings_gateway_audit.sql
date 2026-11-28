-- HQ track 0002 (R1.1): task <-> session binding (lab finding E-16) and the gateway tool-call audit export.
-- Additive, HQ track only (migrations_hq/0001 is never edited). Same hardening as 0001: SECURITY DEFINER functions pin
-- search_path = pg_catalog, pg_temp and schema-qualify every relation; identity always comes from the verified principal
-- (hq.principal / hq.agent_id / hq.gateway), never from function arguments.

-- ── limits (owner-managed configuration read by the definer functions; the runtime role can only read it) ─────────────
CREATE TABLE hq.limits (
  name  text PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9_]{1,60}$'),
  value integer NOT NULL CHECK (value > 0)
);
INSERT INTO hq.limits (name, value) VALUES
  ('gateway_events_per_agent_per_minute', 300),
  ('gateway_events_per_gateway_per_minute', 1500);
ALTER TABLE hq.limits ENABLE ROW LEVEL SECURITY;
CREATE POLICY limits_read ON hq.limits FOR SELECT TO safwan_app USING (true);
GRANT SELECT ON hq.limits TO safwan_app;

-- ── session bindings ───────────────────────────────────────────────────────────────────────────────────────────────────
-- Written ONLY by the control plane (owner principal) when it wakes an agent for a task through the gateway's /hooks, so a
-- model can never pick another tenant's task: the plugin and broker read the binding by (agent, host session key).
-- session_key is the LOGICAL hook key `hook:hq:<id>` (the prefix the gateway restricts with hooks.allowedSessionKeyPrefixes);
-- lookups also accept the agent-scoped stored form `agent:<agentId>:hook:hq:<id>` and normalise it to the same row.
CREATE TABLE hq.session_bindings (
  binding_id    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     text NOT NULL REFERENCES hq.tenants(tenant_id),
  task_id       uuid NOT NULL,
  agent_id      text NOT NULL REFERENCES hq.agents(agent_id),
  gateway       text NOT NULL CHECK (gateway IN ('TD-A', 'TD-B')),
  session_key   text NOT NULL CHECK (session_key ~ '^hook:hq:[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
  bound_by      text NOT NULL CHECK (bound_by ~ '^owner'),
  bound_at      timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz NOT NULL,
  revoked_at    timestamptz,
  superseded_at timestamptz,
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (expires_at > bound_at AND expires_at <= bound_at + interval '24 hours'),
  CHECK ((agent_id IN ('miyar', 'haseen')) = (gateway = 'TD-B'))
);
-- one live binding per (agent, session): an expired or revoked row is superseded before a new one is written
CREATE UNIQUE INDEX session_bindings_one_live ON hq.session_bindings (agent_id, session_key)
  WHERE superseded_at IS NULL AND revoked_at IS NULL;

CREATE FUNCTION hq.session_bindings_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'session bindings are never deleted' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (NEW.binding_id, NEW.tenant_id, NEW.task_id, NEW.agent_id, NEW.gateway, NEW.session_key, NEW.bound_by, NEW.bound_at, NEW.expires_at)
     IS DISTINCT FROM
     (OLD.binding_id, OLD.tenant_id, OLD.task_id, OLD.agent_id, OLD.gateway, OLD.session_key, OLD.bound_by, OLD.bound_at, OLD.expires_at) THEN
    RAISE EXCEPTION 'a session binding is immutable (no retargeting, no extension)' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
     OR (OLD.superseded_at IS NOT NULL AND NEW.superseded_at IS DISTINCT FROM OLD.superseded_at) THEN
    RAISE EXCEPTION 'revocation / supersession is irreversible' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER session_bindings_guard BEFORE UPDATE OR DELETE ON hq.session_bindings
  FOR EACH ROW EXECUTE FUNCTION hq.session_bindings_guard();

-- `agent:<agent>:hook:hq:<id>` -> `hook:hq:<id>` (only when the agent segment is the binding's own agent); NULL if not a hook key.
CREATE FUNCTION hq.logical_hook_key(p_agent text, p_key text) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT CASE
           WHEN p_key ~ '^hook:hq:[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$' THEN p_key
           WHEN pg_catalog.left(p_key, pg_catalog.length('agent:' || p_agent || ':')) = 'agent:' || p_agent || ':'
                AND pg_catalog.substr(p_key, pg_catalog.length('agent:' || p_agent || ':') + 1) ~ '^hook:hq:[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
             THEN pg_catalog.substr(p_key, pg_catalog.length('agent:' || p_agent || ':') + 1)
         END
$$;

CREATE FUNCTION hq.bind_session(p_agent text, p_session_key text, p_tenant text, p_task uuid, p_ttl_seconds integer)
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
BEGIN
  IF NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the control plane (owner principal) binds sessions' USING ERRCODE = 'insufficient_privilege';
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
  VALUES (p_tenant, p_task, p_agent, v_gw, v_key, 'owner:' || coalesce(pg_catalog.current_setting('hq.owner_ref', true), ''),
          pg_catalog.now() + pg_catalog.make_interval(secs => v_ttl::double precision))
  RETURNING session_bindings.binding_id INTO v_id;
  RETURN QUERY SELECT v_id, true;
END
$$;

CREATE FUNCTION hq.unbind_session(p_binding uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the control plane (owner principal) unbinds sessions' USING ERRCODE = 'insufficient_privilege';
  END IF;
  UPDATE hq.session_bindings s SET revoked_at = pg_catalog.now()
   WHERE s.binding_id = p_binding AND s.revoked_at IS NULL AND s.superseded_at IS NULL;
  RETURN FOUND;
END
$$;

-- Gateway lookup. Reads only the CALLER's own bindings through its own gateway, and only while the agent still has access to
-- the bound tenant (access revoked after binding => not bound: fail closed).
ALTER TABLE hq.session_bindings ENABLE ROW LEVEL SECURITY;
CREATE POLICY session_bindings_read ON hq.session_bindings FOR SELECT TO safwan_app
  USING (hq.is_owner()
         OR (agent_id = hq.current_agent() AND gateway = hq.current_gateway() AND hq.agent_can_access(tenant_id, 'read')));
GRANT SELECT ON hq.session_bindings TO safwan_app;   -- writes only through bind_session / unbind_session

-- ── gateway tool-call audit export (append-only, hash-chained, metadata only) ──────────────────────────────────────────
-- What the basht-hq plugin's after_tool_call exporter sends. No free text: identifiers match strict grammars, params are a
-- sha256 digest, the session key is kept only as a digest, and tenant/task are FK-checked (from the session binding when the
-- gateway sends a bound session key).
CREATE TABLE hq.gateway_tool_events (
  seq                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at                 timestamptz NOT NULL DEFAULT now(),
  client_at          timestamptz,
  gateway            text NOT NULL CHECK (gateway IN ('TD-A', 'TD-B')),
  agent_id           text NOT NULL REFERENCES hq.agents(agent_id),
  tool               text NOT NULL CHECK (tool ~ '^[A-Za-z][A-Za-z0-9_.:-]{0,99}$'),
  risk               text NOT NULL CHECK (risk ~ '^[a-z][a-z0-9_()-]{0,39}$'),
  params_digest      text NOT NULL CHECK (params_digest ~ '^[0-9a-f]{64}$'),
  outcome            text NOT NULL CHECK (outcome IN ('ok', 'error', 'unknown')),
  run_id             text CHECK (run_id IS NULL OR run_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:|-]{0,127}$'),
  tool_call_id       text CHECK (tool_call_id IS NULL OR tool_call_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:|-]{0,127}$'),
  session_key_digest text CHECK (session_key_digest IS NULL OR session_key_digest ~ '^[0-9a-f]{32}$'),
  binding_id         uuid REFERENCES hq.session_bindings(binding_id),
  tenant_id          text REFERENCES hq.tenants(tenant_id),
  task_id            uuid,
  claimed_task_id    uuid,          -- a task id the gateway reported that is NOT the bound/verified one (kept as evidence, no FK)
  duration_ms        integer CHECK (duration_ms IS NULL OR duration_ms BETWEEN 0 AND 86400000),
  prev_hash          bytea CHECK (prev_hash IS NULL OR octet_length(prev_hash) = 32),
  hash               bytea NOT NULL CHECK (octet_length(hash) = 32),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (task_id IS NULL OR tenant_id IS NOT NULL),
  -- main exports only its governed tools (hq__ / broker__); its native tools keep their no-network fast path
  CHECK (agent_id <> 'main' OR tool ~ '^(hq|broker)__')
);
CREATE INDEX gateway_events_by_agent_time ON hq.gateway_tool_events (agent_id, at);
CREATE INDEX gateway_events_by_gateway_time ON hq.gateway_tool_events (gateway, at);
-- a retried export of the same host tool call is recorded once
CREATE UNIQUE INDEX gateway_events_once ON hq.gateway_tool_events (gateway, agent_id, run_id, tool_call_id)
  WHERE run_id IS NOT NULL AND tool_call_id IS NOT NULL;
CREATE TRIGGER gateway_events_append_only BEFORE UPDATE OR DELETE ON hq.gateway_tool_events
  FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER gateway_events_no_truncate BEFORE TRUNCATE ON hq.gateway_tool_events
  FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

CREATE FUNCTION hq.gateway_event_row_hash(p_prev bytea, p_seq bigint, p_at timestamptz, p_client_at timestamptz, p_gateway text,
                                          p_agent text, p_tool text, p_risk text, p_digest text, p_outcome text, p_run text,
                                          p_call text, p_skd text, p_binding uuid, p_tenant text, p_task uuid,
                                          p_claimed uuid, p_duration integer) RETURNS bytea
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT pg_catalog.sha256(coalesce(p_prev, '\x'::bytea) || pg_catalog.convert_to(pg_catalog.jsonb_build_array(
    'hq-gw-event-v1', p_seq, (extract(epoch FROM p_at) * 1000000)::bigint, (extract(epoch FROM p_client_at) * 1000000)::bigint,
    p_gateway, p_agent, p_tool, p_risk, p_digest, p_outcome, p_run, p_call, p_skd, p_binding, p_tenant, p_task, p_claimed,
    p_duration)::text,
    'UTF8'))
$$;

-- The ONLY writer. Gateway principal only; agent and gateway from the verified principal. Returns the event's seq and whether it
-- was a duplicate of an already-recorded tool call. Raises HQ429 above the per-agent / per-gateway minute limits.
CREATE FUNCTION hq.gateway_event_append(p_tool text, p_risk text, p_digest text, p_outcome text, p_run text, p_call text,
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
BEGIN
  IF v_agent IS NULL OR v_gw IS NULL THEN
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
  IF (SELECT count(*) FROM hq.gateway_tool_events e WHERE e.agent_id = v_agent AND e.at > v_at - interval '1 minute')
       >= (SELECT l.value FROM hq.limits l WHERE l.name = 'gateway_events_per_agent_per_minute')
     OR (SELECT count(*) FROM hq.gateway_tool_events e WHERE e.gateway = v_gw AND e.at > v_at - interval '1 minute')
       >= (SELECT l.value FROM hq.limits l WHERE l.name = 'gateway_events_per_gateway_per_minute') THEN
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

CREATE FUNCTION hq.gateway_events_verify() RETURNS TABLE (ok boolean, rows_checked bigint, first_bad_seq bigint, head_seq bigint, head_hash text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  r      record;
  v_prev bytea := NULL;
  v_n    bigint := 0;
BEGIN
  IF NOT (hq.is_owner() OR hq.is_overseer()) THEN
    RAISE EXCEPTION 'verification is for the owner and the overseers' USING ERRCODE = 'insufficient_privilege';
  END IF;
  FOR r IN SELECT * FROM hq.gateway_tool_events ORDER BY seq LOOP
    v_n := v_n + 1;
    IF r.prev_hash IS DISTINCT FROM v_prev OR r.hash IS DISTINCT FROM hq.gateway_event_row_hash(
         r.prev_hash, r.seq, r.at, r.client_at, r.gateway, r.agent_id, r.tool, r.risk, r.params_digest, r.outcome, r.run_id,
         r.tool_call_id, r.session_key_digest, r.binding_id, r.tenant_id, r.task_id, r.claimed_task_id, r.duration_ms) THEN
      RETURN QUERY SELECT false, v_n, r.seq, NULL::bigint, NULL::text;
      RETURN;
    END IF;
    v_prev := r.hash;
  END LOOP;
  RETURN QUERY SELECT true, v_n, NULL::bigint, (SELECT max(e.seq) FROM hq.gateway_tool_events e), pg_catalog.encode(v_prev, 'hex');
END
$$;

-- owner + overseers read the export (like audit_events); an agent reads nothing of it (the writer returns its own seq)
ALTER TABLE hq.gateway_tool_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY gateway_events_read ON hq.gateway_tool_events FOR SELECT TO safwan_app USING (hq.is_owner() OR hq.is_overseer());
GRANT SELECT ON hq.gateway_tool_events TO safwan_app;   -- writes only through gateway_event_append

REVOKE ALL ON FUNCTION hq.session_bindings_guard(), hq.logical_hook_key(text, text),
  hq.bind_session(text, text, text, uuid, integer), hq.unbind_session(uuid),
  hq.gateway_event_row_hash(bytea, bigint, timestamptz, timestamptz, text, text, text, text, text, text, text, text, text, uuid, text, uuid, uuid, integer),
  hq.gateway_event_append(text, text, text, text, text, text, text, uuid, text, uuid, uuid, integer, timestamptz),
  hq.gateway_events_verify() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.logical_hook_key(text, text), hq.bind_session(text, text, text, uuid, integer), hq.unbind_session(uuid),
  hq.gateway_event_append(text, text, text, text, text, text, text, uuid, text, uuid, uuid, integer, timestamptz),
  hq.gateway_events_verify() TO safwan_app;
