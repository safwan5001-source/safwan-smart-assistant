-- HQ track 0014 (CP tools): the OVERSIGHT READ-ONLY CROSS-TENANT ACCESS, as a SPECIFIC-SCOPE DELEGATION (owner decision 2026-12-02).
-- Cross-tenant auditing is a separate, independent, read-only access: never a general permission. The OWNER issues an
-- `oversight_read_grant` to ONE oversight agent (miyar / haseen, TD-B): an explicit list of tenants, an explicit list of event
-- classes, a data window, a row cap per call, an expiry; revocable at any time. Without an ACTIVE grant nothing is readable.
-- The only read path is hq.oversight_read(): it re-checks the grant, reduces the fields, caps the rows, rate-limits and writes
-- a use row AND a hash-chained audit event in the same transaction, so there is no read without a trace.
-- It does NOT touch hq.oversight_scopes.all_tenants (0003; seeded OFF) nor POST /audit/list.
-- Additive, HQ track only: 0001..0013 are applied files and are never edited. Same hardening as before.
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role; `python -m app.hq.migrate rollback --confirm-drop-hq` drops the WHOLE track)
--   DROP FUNCTION IF EXISTS hq.oversight_read(uuid, text[], text[], integer, bigint, boolean);
--   DROP INDEX IF EXISTS hq.audit_events_by_tenant_seq;
--   DROP TABLE IF EXISTS hq.oversight_read_uses, hq.oversight_read_grants CASCADE;
--   DROP FUNCTION IF EXISTS hq.oversight_read_grants_guard();
--   DROP FUNCTION IF EXISTS hq.tenant_ids_valid(text[]);
--   DELETE FROM hq.limits WHERE name IN ('oversight_reads_per_grant_per_minute', 'oversight_reads_per_grant_per_hour');
--   DELETE FROM hq.schema_migrations WHERE version = '0014';
-- ROLLBACK-END

-- the read scans the newest rows of the GRANTED tenants only (otherwise a quiet tenant would scan the whole trail)
CREATE INDEX audit_events_by_tenant_seq ON hq.audit_events (tenant_id, seq DESC);

INSERT INTO hq.limits (name, value) VALUES
  ('oversight_reads_per_grant_per_minute', 10),
  ('oversight_reads_per_grant_per_hour', 200)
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
  max_rows      integer NOT NULL CHECK (max_rows BETWEEN 1 AND 200),
  reason        text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 300),
  valid_from    timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz NOT NULL,
  status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),   -- 'expired' is derived from expires_at
  created_by    text NOT NULL CHECK (created_by ~ '^owner'),
  created_at    timestamptz NOT NULL DEFAULT now(),
  revoked_by    text CHECK (revoked_by IS NULL OR revoked_by ~ '^owner'),
  revoked_at    timestamptz,
  revoke_reason text CHECK (revoke_reason IS NULL OR length(revoke_reason) <= 300),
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
      NEW.reason, NEW.valid_from, NEW.expires_at, NEW.created_by, NEW.created_at)
     IS DISTINCT FROM
     (OLD.grant_id, OLD.grantee, OLD.tenant_ids, OLD.event_classes, OLD.allow_detail, OLD.window_from, OLD.window_to, OLD.max_rows,
      OLD.reason, OLD.valid_from, OLD.expires_at, OLD.created_by, OLD.created_at) THEN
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
  audit_seq     bigint NOT NULL
);
CREATE INDEX oversight_read_uses_by_grant ON hq.oversight_read_uses (grant_id, at);
CREATE TRIGGER oversight_read_uses_append_only BEFORE UPDATE OR DELETE ON hq.oversight_read_uses FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER oversight_read_uses_no_truncate BEFORE TRUNCATE ON hq.oversight_read_uses FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

-- THE read path. Identity from the verified principal only (an overseer: TD-B, miyar / haseen). Everything below is decided HERE,
-- not by the caller: the grant must be the caller's, active and inside its validity; requested tenants / classes / detail must be
-- within the grant (a request outside it is REFUSED, never silently narrowed); the row cap is the grant's. Rows are read from the
-- audit trail as the function owner (RLS is bypassed on purpose, the grant IS the authority), restricted to the grant's tenants,
-- classes and data window; platform-wide events (tenant_id NULL) are never returned. Fields are reduced; `detail` only when the
-- grant allows it AND the caller asks for it.
CREATE FUNCTION hq.oversight_read(p_grant uuid, p_tenants text[], p_classes text[], p_limit integer, p_before bigint, p_detail boolean)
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
  v_lim_min integer;
  v_lim_hr  integer;
BEGIN
  IF NOT hq.is_overseer() THEN
    RAISE EXCEPTION 'oversight read is for the oversight agents (TD-B) only' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT * INTO v_g FROM hq.oversight_read_grants g WHERE g.grant_id = p_grant;
  IF NOT FOUND OR v_g.grantee <> v_agent THEN
    RAISE EXCEPTION 'no such oversight read grant' USING ERRCODE = 'HQ404';
  END IF;
  IF v_g.status <> 'active' OR v_g.valid_from > pg_catalog.now() OR v_g.expires_at <= pg_catalog.now() THEN
    RAISE EXCEPTION 'oversight read grant not active' USING ERRCODE = 'HQ403';
  END IF;
  v_tenants := coalesce(p_tenants, v_g.tenant_ids);
  v_classes := coalesce(p_classes, v_g.event_classes);
  IF NOT (v_tenants <@ v_g.tenant_ids) THEN
    RAISE EXCEPTION 'tenant outside the grant' USING ERRCODE = 'HQ422';
  END IF;
  IF NOT (v_classes <@ v_g.event_classes) THEN
    RAISE EXCEPTION 'event class outside the grant' USING ERRCODE = 'HQ422';
  END IF;
  IF coalesce(p_detail, false) AND NOT v_g.allow_detail THEN
    RAISE EXCEPTION 'detail outside the grant' USING ERRCODE = 'HQ422';
  END IF;
  v_limit := least(coalesce(p_limit, v_g.max_rows), v_g.max_rows);
  IF v_limit < 1 THEN
    RAISE EXCEPTION 'limit out of range' USING ERRCODE = 'HQ422';
  END IF;
  -- rate limit per grant, serialised so concurrent calls cannot slip past it
  PERFORM pg_catalog.pg_advisory_xact_lock(726202418, pg_catalog.hashtext(v_g.grant_id::text));
  v_lim_min := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'oversight_reads_per_grant_per_minute'), 10);
  v_lim_hr  := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'oversight_reads_per_grant_per_hour'), 200);
  IF (SELECT pg_catalog.count(*) FROM hq.oversight_read_uses u WHERE u.grant_id = v_g.grant_id AND u.at > pg_catalog.now() - interval '1 minute') >= v_lim_min
     OR (SELECT pg_catalog.count(*) FROM hq.oversight_read_uses u WHERE u.grant_id = v_g.grant_id AND u.at > pg_catalog.now() - interval '1 hour') >= v_lim_hr THEN
    RAISE EXCEPTION 'oversight read rate limit' USING ERRCODE = 'HQ429';
  END IF;
  SELECT coalesce(pg_catalog.jsonb_agg(x.j ORDER BY x.seq DESC), '[]'::jsonb), pg_catalog.count(*), pg_catalog.min(x.seq)
    INTO v_rows, v_n, v_next
    FROM (SELECT a.seq,
                 pg_catalog.jsonb_build_object(
                   'seq', a.seq,
                   'at', pg_catalog.to_char(a.at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                   'tenant_id', a.tenant_id, 'task_id', a.task_id, 'agent_id', a.agent_id, 'action', a.action,
                   'class', pg_catalog.split_part(a.action, '.', 1), 'outcome', a.outcome, 'risk', a.risk,
                   'hash', pg_catalog.encode(a.hash, 'hex'))
                 || CASE WHEN coalesce(p_detail, false) THEN pg_catalog.jsonb_build_object('detail', a.detail) ELSE '{}'::jsonb END AS j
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
  v_seq := hq.audit_append('agent:' || v_agent, 'TD-B', v_agent, NULL, NULL, 'oversight.read', NULL, NULL, 'ok', NULL,
                           pg_catalog.jsonb_build_object('grant', v_g.grant_id, 'rows', v_n, 'tenants', v_tenants, 'classes', v_classes,
                                                         'detail', coalesce(p_detail, false), 'before_seq', p_before));
  INSERT INTO hq.oversight_read_uses (grant_id, agent_id, tenant_ids, event_classes, rows_returned, detail_returned, audit_seq)
  VALUES (v_g.grant_id, v_agent, v_tenants, v_classes, v_n, coalesce(p_detail, false), v_seq);
  RETURN pg_catalog.jsonb_build_object('grant_id', v_g.grant_id, 'events', coalesce(v_rows, '[]'::jsonb), 'returned', v_n, 'more', v_more,
                                       'next_before_seq', CASE WHEN v_more THEN v_next END, 'row_cap', v_limit,
                                       'tenants', v_tenants, 'classes', v_classes, 'detail', coalesce(p_detail, false),
                                       'window_from', v_g.window_from, 'window_to', v_g.window_to, 'expires_at', v_g.expires_at,
                                       'audit_seq', v_seq);
END
$$;

ALTER TABLE hq.oversight_read_grants ENABLE ROW LEVEL SECURITY;
CREATE POLICY oversight_read_grants_read ON hq.oversight_read_grants FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_overseer() AND grantee = hq.current_agent()));
CREATE POLICY oversight_read_grants_owner_insert ON hq.oversight_read_grants FOR INSERT TO safwan_app WITH CHECK (hq.is_owner());
CREATE POLICY oversight_read_grants_owner_update ON hq.oversight_read_grants FOR UPDATE TO safwan_app
  USING (hq.is_owner()) WITH CHECK (hq.is_owner());
GRANT SELECT, INSERT ON hq.oversight_read_grants TO safwan_app;
GRANT UPDATE (status, revoked_by, revoked_at, revoke_reason) ON hq.oversight_read_grants TO safwan_app;

ALTER TABLE hq.oversight_read_uses ENABLE ROW LEVEL SECURITY;
CREATE POLICY oversight_read_uses_read ON hq.oversight_read_uses FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_overseer() AND agent_id = hq.current_agent()));
GRANT SELECT ON hq.oversight_read_uses TO safwan_app;   -- inserts only through hq.oversight_read

REVOKE ALL ON FUNCTION hq.tenant_ids_valid(text[]), hq.oversight_read_grants_guard(),
  hq.oversight_read(uuid, text[], text[], integer, bigint, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.tenant_ids_valid(text[]), hq.oversight_read(uuid, text[], text[], integer, bigint, boolean) TO safwan_app;
