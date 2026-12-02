-- HQ track 0014 (CP tools): the OVERSIGHT READ-ONLY CROSS-TENANT ACCESS, as a SPECIFIC-SCOPE DELEGATION (owner decision 2026-12-02).
-- Cross-tenant auditing is a separate, independent, read-only access: never a general permission. The OWNER issues an
-- `oversight_read_grant` to ONE oversight agent (miyar / haseen, TD-B): an explicit list of tenants, an explicit list of event
-- classes, a data window, a row cap per call, an expiry; revocable at any time. Without an ACTIVE grant nothing is readable.
-- The only read path is hq.oversight_read(): it re-checks the grant, reduces the fields, caps the rows, rate-limits and writes
-- a use row AND a hash-chained audit event in the same transaction, so there is no read without a trace.
-- It does NOT touch POST /audit/list (which stays strictly per tenant: 0015 removes the old all_tenants switch).
-- Additive, HQ track only: 0001..0012 are applied files and are never edited. 0013 and this file were revised IN PLACE in round 4 of
-- the CP-tools review (unmerged branch, nothing deployed): the audit-task binding no longer counts a `proposed` task, the bound audit
-- task must belong to one of the grant's tenants, and an overseer sees (RLS) only grants / uses of tenants of a live audit binding.
-- A database that applied the earlier text of 0013 / 0014 must be reset (lab / staging only). Same hardening as before.
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role; `python -m app.hq.migrate rollback --confirm-drop-hq` drops the WHOLE track)
--   DROP FUNCTION IF EXISTS hq.oversight_read(uuid, text[], text[], integer, bigint, boolean, text, uuid);
--   DROP INDEX IF EXISTS hq.audit_events_by_tenant_seq;
--   DROP TABLE IF EXISTS hq.oversight_read_uses, hq.oversight_read_grants CASCADE;
--   DROP FUNCTION IF EXISTS hq.oversight_read_grants_guard();
--   DROP FUNCTION IF EXISTS hq.has_audit_binding(text[]);
--   DROP FUNCTION IF EXISTS hq.tenant_ids_valid(text[]);
--   DELETE FROM hq.limits WHERE name IN ('oversight_reads_per_grant_per_minute', 'oversight_reads_per_grant_per_hour',
--     'oversight_reads_per_grantee_per_minute', 'oversight_reads_per_grantee_per_hour');
--   DELETE FROM hq.schema_migrations WHERE version = '0014';
-- ROLLBACK-END

-- the read scans the newest rows of the GRANTED tenants only (otherwise a quiet tenant would scan the whole trail)
CREATE INDEX audit_events_by_tenant_seq ON hq.audit_events (tenant_id, seq DESC);

INSERT INTO hq.limits (name, value) VALUES
  ('oversight_reads_per_grant_per_minute', 10),
  ('oversight_reads_per_grant_per_hour', 200),
  ('oversight_reads_per_grantee_per_minute', 20),       -- all of one overseer's grants together (overlapping grants do not add up)
  ('oversight_reads_per_grantee_per_hour', 400)
ON CONFLICT (name) DO NOTHING;

-- tenant ids only: a strict grammar that cannot contain `*`, `%` or any wildcard, no duplicates, 1..10 entries
CREATE FUNCTION hq.tenant_ids_valid(p_tenants text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT p_tenants IS NOT NULL AND pg_catalog.cardinality(p_tenants) BETWEEN 1 AND 10
     AND pg_catalog.array_position(p_tenants, NULL::text) IS NULL
     AND (SELECT pg_catalog.count(*) = pg_catalog.count(DISTINCT t) AND pg_catalog.bool_and(t ~ '^[a-z][a-z0-9-]{1,47}$')
            FROM pg_catalog.unnest(p_tenants) AS t)
$$;

-- the caller (an overseer) holds a live session binding to an AUDIT task (kind audit_request / evidence_request) IN ONE OF p_tenants
-- (round 4: a live audit task of one tenant opens only the grants that cover that tenant)
CREATE FUNCTION hq.has_audit_binding(p_tenants text[]) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_overseer() AND EXISTS (
    SELECT 1 FROM hq.session_bindings b JOIN hq.tasks t ON t.tenant_id = b.tenant_id AND t.task_id = b.task_id
     WHERE b.agent_id = hq.current_agent() AND b.gateway = hq.current_gateway() AND b.tenant_id = ANY (p_tenants)
       AND b.superseded_at IS NULL AND b.revoked_at IS NULL AND b.expires_at > pg_catalog.now()
       AND t.state NOT IN ('proposed', 'done', 'failed', 'cancelled') AND t.assignee = b.agent_id AND t.kind IN ('audit_request', 'evidence_request')
       AND hq.agent_can_access(b.tenant_id, 'read'))
$$;

CREATE TABLE hq.oversight_read_grants (
  grant_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  grantee       text NOT NULL REFERENCES hq.agents(agent_id) CHECK (grantee IN ('miyar', 'haseen')),
  tenant_ids    text[] NOT NULL CHECK (hq.tenant_ids_valid(tenant_ids)),
  -- the first segment of audit_events.action (task.create -> task, refused.hq_x -> refused); administrative classes (agent, tenant,
  -- kill_switch, quota, usage, oversight_read_grant) are deliberately not grantable
  event_classes text[] NOT NULL CHECK (cardinality(event_classes) BETWEEN 1 AND 20
                                       AND event_classes <@ ARRAY['task', 'grant', 'grant_request', 'approval', 'effect', 'egress',
                                                                  'knowledge', 'session', 'budget', 'business', 'broker', 'refused',
                                                                  'oversight', 'artifact', 'note', 'visual_asset']::text[]),
  allow_detail  boolean NOT NULL DEFAULT false,
  window_from   timestamptz NOT NULL,          -- the DATA window: only events with window_from <= at < window_to are readable
  window_to     timestamptz NOT NULL,
  max_rows      integer NOT NULL CHECK (max_rows BETWEEN 1 AND 200),             -- per call
  max_total_rows integer NOT NULL CHECK (max_total_rows BETWEEN 1 AND 100000),    -- over the grant's whole life (review M: volume bound)
  max_calls     integer NOT NULL CHECK (max_calls BETWEEN 1 AND 1000),            -- reads over the grant's whole life
  reason        text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 300),
  valid_from    timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz NOT NULL,
  status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),   -- 'expired' is derived from expires_at
  created_by    text NOT NULL CHECK (created_by ~ '^owner'),
  created_at    timestamptz NOT NULL DEFAULT now(),
  revoked_by    text CHECK (revoked_by IS NULL OR revoked_by ~ '^owner'),
  revoked_at    timestamptz,
  revoke_reason text CHECK (revoke_reason IS NULL OR length(revoke_reason) <= 300),
  CHECK (max_total_rows >= max_rows),
  CHECK (window_to > window_from AND window_to <= window_from + interval '90 days'),
  CHECK (expires_at > valid_from AND expires_at <= valid_from + interval '30 days'),
  CHECK ((status = 'revoked') = (revoked_at IS NOT NULL AND revoked_by IS NOT NULL))
);
CREATE INDEX oversight_read_grants_by_grantee ON hq.oversight_read_grants (grantee) WHERE status = 'active';

-- identity immutable (no widening: a new scope is a NEW grant); the only change is active -> revoked, by the owner; never deleted
CREATE FUNCTION hq.oversight_read_grants_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'oversight read grants are never deleted' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (NEW.grant_id, NEW.grantee, NEW.tenant_ids, NEW.event_classes, NEW.allow_detail, NEW.window_from, NEW.window_to, NEW.max_rows,
      NEW.max_total_rows, NEW.max_calls, NEW.reason, NEW.valid_from, NEW.expires_at, NEW.created_by, NEW.created_at)
     IS DISTINCT FROM
     (OLD.grant_id, OLD.grantee, OLD.tenant_ids, OLD.event_classes, OLD.allow_detail, OLD.window_from, OLD.window_to, OLD.max_rows,
      OLD.max_total_rows, OLD.max_calls, OLD.reason, OLD.valid_from, OLD.expires_at, OLD.created_by, OLD.created_at) THEN
    RAISE EXCEPTION 'an oversight read grant is immutable (issue a new one)' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the owner revokes an oversight read grant' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT (OLD.status = 'active' AND NEW.status = 'revoked') THEN
    RAISE EXCEPTION 'revocation is irreversible' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER oversight_read_grants_guard BEFORE UPDATE OR DELETE ON hq.oversight_read_grants
  FOR EACH ROW EXECUTE FUNCTION hq.oversight_read_grants_guard();
CREATE TRIGGER oversight_read_grants_no_truncate BEFORE TRUNCATE ON hq.oversight_read_grants
  FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

-- one row per successful read (what was asked, how many rows left); the rate limit counts these
CREATE TABLE hq.oversight_read_uses (
  use_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  grant_id      uuid NOT NULL REFERENCES hq.oversight_read_grants(grant_id),
  agent_id      text NOT NULL REFERENCES hq.agents(agent_id),
  at            timestamptz NOT NULL DEFAULT now(),
  tenant_ids    text[] NOT NULL,
  event_classes text[] NOT NULL,
  rows_returned integer NOT NULL CHECK (rows_returned BETWEEN 0 AND 200),
  detail_returned boolean NOT NULL,
  audit_seq     bigint NOT NULL,
  task_tenant   text NOT NULL,          -- the audit task the read was made from (live session binding, owner decision 2026-12-02)
  task_id       uuid NOT NULL
);
CREATE INDEX oversight_read_uses_by_grant ON hq.oversight_read_uses (grant_id, at);
CREATE TRIGGER oversight_read_uses_append_only BEFORE UPDATE OR DELETE ON hq.oversight_read_uses FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER oversight_read_uses_no_truncate BEFORE TRUNCATE ON hq.oversight_read_uses FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

-- THE read path. Identity from the verified principal only (an overseer: TD-B, miyar / haseen). Everything below is decided HERE,
-- not by the caller: the grant must be the caller's, active and inside its validity (the row is locked FOR SHARE, so an owner
-- revoke that commits later waits for this read, and a read that starts after the revoke commits is refused); requested tenants /
-- classes / detail / limit outside the grant are REFUSED, never silently narrowed; an EMPTY list is refused (it never means
-- "everything"); the grant's total-rows and total-calls budgets and the per-grant and per-grantee rate limits are checked under
-- advisory locks. Rows are read from the audit trail as the function owner (RLS is bypassed on purpose, the grant IS the
-- authority), restricted to the grant's tenants, classes and data window; platform-wide events (tenant_id NULL) are never returned.
-- The caller must also hold a live session binding to an audit task (A, below). Fields are reduced; `detail` only when the grant allows it AND the caller asks for it. The use row and the audit events (one
-- aggregate event plus ONE PER TENANT read, with tenant_id set, so each tenant's own trail shows the read) are written in the
-- same transaction as the read.
CREATE FUNCTION hq.oversight_read(p_grant uuid, p_tenants text[], p_classes text[], p_limit integer, p_before bigint, p_detail boolean,
                                  p_task_tenant text, p_task uuid)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_agent   text := hq.current_agent();
  v_g       hq.oversight_read_grants%ROWTYPE;
  v_tenants text[];
  v_classes text[];
  v_limit   integer;
  v_rows    jsonb;
  v_n       integer;
  v_more    boolean;
  v_next    bigint;
  v_seq     bigint;
  v_t       text;
  v_used_rows  bigint;
  v_used_calls bigint;
  v_remaining  bigint;
  v_detail  boolean := coalesce(p_detail, false);
  v_kind    text;
BEGIN
  IF NOT hq.is_overseer() THEN
    RAISE EXCEPTION 'oversight read is for the oversight agents (TD-B) only' USING ERRCODE = 'insufficient_privilege';
  END IF;
  -- lock order: grantee, grant (advisory), then the grant row FOR SHARE; the audit chain lock is taken last (inside audit_append)
  PERFORM pg_catalog.pg_advisory_xact_lock(726202421, pg_catalog.hashtext(v_agent));
  PERFORM pg_catalog.pg_advisory_xact_lock(726202418, pg_catalog.hashtext(p_grant::text));
  -- (A) a stolen overseer key alone reads nothing: the call must come from a LIVE session binding of this overseer to an AUDIT task
  -- (kind audit_request / evidence_request), re-checked here and held FOR SHARE until commit; the task is recorded on every event
  IF p_task_tenant IS NULL OR p_task IS NULL OR NOT hq.lock_live_binding(p_task_tenant, p_task) THEN
    RAISE EXCEPTION 'no live audit-task session binding' USING ERRCODE = 'HQ401';
  END IF;
  SELECT t.kind INTO v_kind FROM hq.tasks t WHERE t.tenant_id = p_task_tenant AND t.task_id = p_task;
  IF v_kind IS NULL OR v_kind NOT IN ('audit_request', 'evidence_request') THEN
    RAISE EXCEPTION 'the bound task is not an audit task' USING ERRCODE = 'HQ401';
  END IF;
  SELECT * INTO v_g FROM hq.oversight_read_grants g WHERE g.grant_id = p_grant FOR SHARE;
  IF NOT FOUND OR v_g.grantee <> v_agent THEN
    RAISE EXCEPTION 'no such oversight read grant' USING ERRCODE = 'HQ404';
  END IF;
  IF v_g.status <> 'active' OR v_g.valid_from > pg_catalog.now() OR v_g.expires_at <= pg_catalog.now() THEN
    RAISE EXCEPTION 'oversight read grant not active' USING ERRCODE = 'HQ403';
  END IF;
  -- (round 4) the audit task the read is made from must belong to one of the grant's tenants: a live audit task of another tenant does
  -- not open this grant (docs/hq/CP_TOOLS_DESIGN.md section 12 A)
  IF NOT (p_task_tenant = ANY (v_g.tenant_ids)) THEN
    RAISE EXCEPTION 'the bound audit task is outside the grant tenants' USING ERRCODE = 'HQ403';
  END IF;
  IF (p_tenants IS NOT NULL AND pg_catalog.cardinality(p_tenants) = 0) OR (p_classes IS NOT NULL AND pg_catalog.cardinality(p_classes) = 0) THEN
    RAISE EXCEPTION 'an empty list is not a request' USING ERRCODE = 'HQ422';
  END IF;
  v_tenants := coalesce(p_tenants, v_g.tenant_ids);
  v_classes := coalesce(p_classes, v_g.event_classes);
  IF NOT (v_tenants <@ v_g.tenant_ids) THEN
    RAISE EXCEPTION 'tenant outside the grant' USING ERRCODE = 'HQ422';
  END IF;
  IF NOT (v_classes <@ v_g.event_classes) THEN
    RAISE EXCEPTION 'event class outside the grant' USING ERRCODE = 'HQ422';
  END IF;
  IF v_detail AND NOT v_g.allow_detail THEN
    RAISE EXCEPTION 'detail outside the grant' USING ERRCODE = 'HQ422';
  END IF;
  IF p_limit IS NOT NULL AND (p_limit < 1 OR p_limit > v_g.max_rows) THEN
    RAISE EXCEPTION 'limit outside the grant' USING ERRCODE = 'HQ422';
  END IF;
  v_limit := coalesce(p_limit, v_g.max_rows);
  -- rate limits: per grant and for all of the grantee's grants together
  IF (SELECT pg_catalog.count(*) FROM hq.oversight_read_uses u WHERE u.grant_id = v_g.grant_id AND u.at > pg_catalog.now() - interval '1 minute')
        >= coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'oversight_reads_per_grant_per_minute'), 10)
     OR (SELECT pg_catalog.count(*) FROM hq.oversight_read_uses u WHERE u.grant_id = v_g.grant_id AND u.at > pg_catalog.now() - interval '1 hour')
        >= coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'oversight_reads_per_grant_per_hour'), 200)
     OR (SELECT pg_catalog.count(*) FROM hq.oversight_read_uses u WHERE u.agent_id = v_agent AND u.at > pg_catalog.now() - interval '1 minute')
        >= coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'oversight_reads_per_grantee_per_minute'), 20)
     OR (SELECT pg_catalog.count(*) FROM hq.oversight_read_uses u WHERE u.agent_id = v_agent AND u.at > pg_catalog.now() - interval '1 hour')
        >= coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'oversight_reads_per_grantee_per_hour'), 400) THEN
    RAISE EXCEPTION 'oversight read rate limit' USING ERRCODE = 'HQ429';
  END IF;
  -- the grant's lifetime budget (volume, not speed)
  SELECT coalesce(pg_catalog.sum(u.rows_returned), 0), pg_catalog.count(*) INTO v_used_rows, v_used_calls
    FROM hq.oversight_read_uses u WHERE u.grant_id = v_g.grant_id;
  IF v_used_calls >= v_g.max_calls OR v_used_rows >= v_g.max_total_rows THEN
    RAISE EXCEPTION 'oversight read budget exhausted' USING ERRCODE = 'HQ403';
  END IF;
  v_remaining := v_g.max_total_rows - v_used_rows;
  v_limit := least(v_limit, v_remaining::integer);          -- the last call returns what is left of the budget, and says so
  SELECT coalesce(pg_catalog.jsonb_agg(x.j ORDER BY x.seq DESC), '[]'::jsonb), pg_catalog.count(*)
    INTO v_rows, v_n
    FROM (SELECT a.seq,
                 pg_catalog.jsonb_build_object(
                   'seq', a.seq,
                   'at', pg_catalog.to_char(a.at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                   'tenant_id', a.tenant_id, 'task_id', a.task_id, 'agent_id', a.agent_id, 'action', a.action,
                   'class', pg_catalog.split_part(a.action, '.', 1), 'outcome', a.outcome, 'risk', a.risk,
                   'hash', pg_catalog.encode(a.hash, 'hex'))
                 || CASE WHEN v_detail THEN pg_catalog.jsonb_build_object('detail', a.detail) ELSE '{}'::jsonb END AS j
            FROM hq.audit_events a
           WHERE a.tenant_id = ANY (v_tenants)
             AND pg_catalog.split_part(a.action, '.', 1) = ANY (v_classes)
             AND a.at >= v_g.window_from AND a.at < v_g.window_to
             AND (p_before IS NULL OR a.seq < p_before)
           ORDER BY a.seq DESC
           LIMIT v_limit + 1) x;
  v_more := v_n > v_limit;
  IF v_more THEN                       -- fetched one row beyond the cap only to know whether more exist: drop it
    v_rows := (SELECT pg_catalog.jsonb_agg(e.value ORDER BY e.ord) FROM pg_catalog.jsonb_array_elements(v_rows) WITH ORDINALITY AS e(value, ord)
                WHERE e.ord <= v_limit);
    v_n := v_limit;
  END IF;
  v_next := CASE WHEN v_n > 0 THEN (v_rows -> (v_n - 1) ->> 'seq')::bigint END;
  v_seq := hq.audit_append('agent:' || v_agent, 'TD-B', v_agent, NULL, p_task, 'oversight.read', NULL, NULL, 'ok', NULL,
                           pg_catalog.jsonb_build_object('bound_task', p_task, 'bound_tenant', p_task_tenant, 'grant', v_g.grant_id, 'rows', v_n, 'tenants', v_tenants, 'classes', v_classes,
                                                         'detail', v_detail, 'before_seq', p_before));
  FOREACH v_t IN ARRAY v_tenants LOOP        -- each tenant's own trail shows that, and how much of it, was read
    PERFORM hq.audit_append('agent:' || v_agent, 'TD-B', v_agent, v_t, p_task, 'oversight.read', NULL, NULL, 'ok', NULL,
                            pg_catalog.jsonb_build_object('bound_task', p_task, 'bound_tenant', p_task_tenant, 'grant', v_g.grant_id, 'aggregate_seq', v_seq, 'classes', v_classes, 'detail', v_detail,
                                                          'rows', (SELECT pg_catalog.count(*) FROM pg_catalog.jsonb_array_elements(coalesce(v_rows, '[]'::jsonb)) AS r(value)
                                                                    WHERE r.value ->> 'tenant_id' = v_t)));
  END LOOP;
  INSERT INTO hq.oversight_read_uses (grant_id, agent_id, tenant_ids, event_classes, rows_returned, detail_returned, audit_seq, task_tenant, task_id)
  VALUES (v_g.grant_id, v_agent, v_tenants, v_classes, v_n, v_detail, v_seq, p_task_tenant, p_task);
  RETURN pg_catalog.jsonb_build_object('grant_id', v_g.grant_id, 'events', coalesce(v_rows, '[]'::jsonb), 'returned', v_n, 'more', v_more,
                                       'next_before_seq', CASE WHEN v_more THEN v_next END, 'row_cap', v_limit,
                                       'tenants', v_tenants, 'classes', v_classes, 'detail', v_detail,
                                       'window_from', v_g.window_from, 'window_to', v_g.window_to, 'expires_at', v_g.expires_at,
                                       'audit_seq', v_seq, 'bound_task_id', p_task,
                                       'budget', pg_catalog.jsonb_build_object('calls_used', v_used_calls + 1, 'calls_max', v_g.max_calls,
                                                                                'rows_used', v_used_rows + v_n, 'rows_max', v_g.max_total_rows));
END
$$;

ALTER TABLE hq.oversight_read_grants ENABLE ROW LEVEL SECURITY;
CREATE POLICY oversight_read_grants_read ON hq.oversight_read_grants FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_overseer() AND grantee = hq.current_agent() AND hq.has_audit_binding(tenant_ids)));
CREATE POLICY oversight_read_grants_owner_insert ON hq.oversight_read_grants FOR INSERT TO safwan_app WITH CHECK (hq.is_owner());
CREATE POLICY oversight_read_grants_owner_update ON hq.oversight_read_grants FOR UPDATE TO safwan_app
  USING (hq.is_owner()) WITH CHECK (hq.is_owner());
GRANT SELECT, INSERT ON hq.oversight_read_grants TO safwan_app;
GRANT UPDATE (status, revoked_by, revoked_at, revoke_reason) ON hq.oversight_read_grants TO safwan_app;

ALTER TABLE hq.oversight_read_uses ENABLE ROW LEVEL SECURITY;
CREATE POLICY oversight_read_uses_read ON hq.oversight_read_uses FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_overseer() AND agent_id = hq.current_agent() AND hq.has_audit_binding(tenant_ids)));
GRANT SELECT ON hq.oversight_read_uses TO safwan_app;   -- inserts only through hq.oversight_read

REVOKE ALL ON FUNCTION hq.tenant_ids_valid(text[]), hq.has_audit_binding(text[]), hq.oversight_read_grants_guard(),
  hq.oversight_read(uuid, text[], text[], integer, bigint, boolean, text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.tenant_ids_valid(text[]), hq.has_audit_binding(text[]), hq.oversight_read(uuid, text[], text[], integer, bigint, boolean, text, uuid) TO safwan_app;
