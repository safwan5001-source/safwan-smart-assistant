-- HQ track 0013 (CP tools): the control-plane side of three agent tools that every shipped agent spec allow-lists but that had no
-- route: hq__grant_request (an agent ASKS the owner for a narrow, task-scoped permission), hq__artifact_put (versioned, immutable
-- task artifacts) and hq__note_put (append-only working notes). Design: docs/hq/CP_TOOLS_DESIGN.md.
-- Additive, HQ track only: 0001..0012 are applied files and are never edited. (This file itself was revised IN PLACE in round 4 of the
-- CP-tools review, before anything of the HQ track was deployed or merged: `proposed` tasks no longer count as live bindings, and
-- task_chain / task_related answer only for a tenant the caller may read. A database that applied the earlier text must be reset; lab /
-- staging only.) Same hardening as before: SECURITY DEFINER functions
-- pin search_path = pg_catalog, pg_temp, schema-qualify every relation and take identity ONLY from the verified principal settings
-- (hq.principal / hq.agent_id / hq.gateway), never from arguments. Nothing here is active by default: every table starts empty and
-- every route sits behind HQ_CONTROL_PLANE_ENABLED like the rest of the control plane.
--
-- Writes to the new tables happen only through the definer functions below (no INSERT grant for the runtime role); artifacts
-- and notes are append-only (trigger + no UPDATE / DELETE grant); a grant request is mutable only by the owner's decision (or the
-- expiry sweep) and never deleted.
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role; `python -m app.hq.migrate rollback --confirm-drop-hq` drops the WHOLE track)
--   DROP TABLE IF EXISTS hq.grant_requests, hq.artifacts, hq.notes, hq.dlp_refusals, hq.grantable_operations CASCADE;
--   DROP FUNCTION IF EXISTS hq.grant_request_create(text, uuid, text[], text, integer, text, text);
--   DROP FUNCTION IF EXISTS hq.grant_requests_sweep();
--   DROP FUNCTION IF EXISTS hq.artifact_put(text, uuid, text, text, text, text, text);
--   DROP FUNCTION IF EXISTS hq.note_put(text, uuid, text, text, text, text);
--   DROP FUNCTION IF EXISTS hq.dlp_gate();
--   DROP FUNCTION IF EXISTS hq.dlp_refusal_record(text, text, text);
--   DROP FUNCTION IF EXISTS hq.dlp_reference();
--   DROP FUNCTION IF EXISTS hq.operation_enabled(text);
--   DROP FUNCTION IF EXISTS hq.operation_grantable(text);
--   DROP FUNCTION IF EXISTS hq.task_scope_visible(text, uuid);
--   DROP FUNCTION IF EXISTS hq.task_related(text, uuid, uuid);
--   DROP FUNCTION IF EXISTS hq.task_chain(text, uuid);
--   DROP FUNCTION IF EXISTS hq.lock_live_binding(text, uuid);
--   DROP FUNCTION IF EXISTS hq.has_live_binding(text, uuid);
--   DROP FUNCTION IF EXISTS hq.is_gateway_agent();
--   DROP FUNCTION IF EXISTS hq.ops_valid(text[]);
--   DROP FUNCTION IF EXISTS hq.grant_requests_guard();
--   DELETE FROM hq.limits WHERE name IN ('grant_requests_per_agent_per_hour', 'grant_requests_pending_per_agent',
--     'grant_requests_per_agent_tenant_per_hour', 'artifact_puts_per_agent_per_hour', 'artifact_task_bytes_max', 'note_puts_per_agent_per_hour',
--     'notes_per_tenant_gateway_max', 'notes_per_agent_tenant_max', 'dlp_refusals_per_agent_per_hour', 'dlp_refusals_per_agent_per_day',
--     'dlp_leak_alert_per_agent_per_day');
--   DELETE FROM hq.schema_migrations WHERE version = '0013';
-- ROLLBACK-END

-- ── helpers ───────────────────────────────────────────────────────────────────────────────────────────────────────────
-- a GATEWAY AGENT principal (not the owner, not the broker, not the dispatcher): hq.current_agent() also answers for the broker
CREATE FUNCTION hq.is_gateway_agent() RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT coalesce(pg_catalog.current_setting('hq.principal', true) = 'agent', false) $$;

-- the caller has a LIVE session binding (not superseded / revoked / expired; its task not finished, not still `proposed` (round 4:
-- an owner-gated delegation is not live before the owner accepts it) and still assigned to the agent; the agent still has access to
-- the tenant) in the tenant, and for p_task when given. Same rule as the API's
-- store._LIVE_BINDING, re-asserted here so the definer functions below never rely on the API alone. STABLE: used by RLS policies.
CREATE FUNCTION hq.has_live_binding(p_tenant text, p_task uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_gateway_agent() AND EXISTS (
    SELECT 1 FROM hq.session_bindings b JOIN hq.tasks t ON t.tenant_id = b.tenant_id AND t.task_id = b.task_id
     WHERE b.agent_id = hq.current_agent() AND b.gateway = hq.current_gateway()
       AND b.tenant_id = p_tenant AND (p_task IS NULL OR b.task_id = p_task)
       AND b.superseded_at IS NULL AND b.revoked_at IS NULL AND b.expires_at > pg_catalog.now()
       AND t.state NOT IN ('proposed', 'done', 'failed', 'cancelled') AND t.assignee = b.agent_id
       AND hq.agent_can_access(b.tenant_id, 'read'))
$$;

-- The same check for the WRITE definers, holding FOR SHARE locks on the binding and task rows until the transaction ends: an
-- unbind / revoke / task transition that commits after the check must wait for the write to finish (review L: TOCTOU).
CREATE FUNCTION hq.lock_live_binding(p_tenant text, p_task uuid) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NOT hq.is_gateway_agent() THEN
    RETURN false;
  END IF;
  PERFORM 1 FROM hq.session_bindings b JOIN hq.tasks t ON t.tenant_id = b.tenant_id AND t.task_id = b.task_id
   WHERE b.agent_id = hq.current_agent() AND b.gateway = hq.current_gateway()
     AND b.tenant_id = p_tenant AND (p_task IS NULL OR b.task_id = p_task)
     AND b.superseded_at IS NULL AND b.revoked_at IS NULL AND b.expires_at > pg_catalog.now()
     AND t.state NOT IN ('proposed', 'done', 'failed', 'cancelled') AND t.assignee = b.agent_id
     AND hq.agent_can_access(b.tenant_id, 'read')
   FOR SHARE OF b, t;
  RETURN FOUND;
END
$$;

CREATE FUNCTION hq.ops_valid(p_ops text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT p_ops IS NOT NULL AND pg_catalog.cardinality(p_ops) >= 1 AND pg_catalog.array_position(p_ops, NULL::text) IS NULL
     AND (SELECT pg_catalog.count(*) = pg_catalog.count(DISTINCT o) AND pg_catalog.bool_and(o ~ '^[a-z][a-z0-9_.:-]{0,78}$')
            FROM pg_catalog.unnest(p_ops) AS o)
$$;

-- ── the grant vocabulary (review L: it was enforced only in Python; owner decision 2026-12-02: nothing is activated on caps that
-- nothing enforces) ─────────────────────────────────────────────────────────────────────────────────────────────────────────
-- The operations an agent may ASK for: the plugin's risk-table tools that need an owner grant (plugins/basht-hq/lib/risk.mjs,
-- entries with grant: true), as exact names or `prefix*` patterns, with the `default_caps` an approval would carry.
-- `caps_enforced` says whether ANY executor enforces those caps today. The protection of every operation below depends on its caps
-- (spend, call counts) and no broker enforces them yet, so every row is seeded FALSE and NONE is grantable: hq.grant_request_create
-- refuses the request ('operation caps not enforced') and the owner's decide route refuses to issue the grant. The rows stay so that an
-- operation can be switched on, by a migration (or owner SQL; the runtime role has SELECT only), once its executor enforces the caps:
--   UPDATE hq.grantable_operations SET caps_enforced = true WHERE pattern = '<pattern>';
CREATE TABLE hq.grantable_operations (
  pattern       text PRIMARY KEY CHECK (pattern ~ '^[a-z][a-z0-9_.:-]{0,78}\*?$'),
  description   text NOT NULL CHECK (length(btrim(description)) BETWEEN 1 AND 200),
  default_caps  jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(default_caps) = 'object' AND pg_column_size(default_caps) <= 512),
  caps_enforced boolean NOT NULL DEFAULT false
);
INSERT INTO hq.grantable_operations (pattern, description, default_caps, caps_enforced) VALUES
  ('broker__daftra_propose*',     'Daftra proposals (financial documents) through the broker',   '{"max_uses": 10}', false),
  ('broker__github_branch_create', 'Create a GitHub branch through the broker',                    '{"max_uses": 5}', false),
  ('broker__github_commit_files',  'Commit files to a GitHub branch through the broker',           '{"max_uses": 20}', false),
  ('broker__github_pr_open',       'Open a GitHub pull request through the broker',                '{"max_uses": 3}', false),
  ('broker__media_*',              'Paid media generation through the broker (cost class)',        '{"max_uses": 10, "max_usd": 5}', false)
ON CONFLICT (pattern) DO NOTHING;

CREATE FUNCTION hq.operation_grantable(p_op text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT p_op ~ '^[a-z][a-z0-9_.:-]{0,78}$' AND EXISTS (
    SELECT 1 FROM hq.grantable_operations g
     WHERE g.pattern = p_op
        OR (pg_catalog.right(g.pattern, 1) = '*' AND pg_catalog.left(p_op, pg_catalog.length(g.pattern) - 1) = pg_catalog.left(g.pattern, pg_catalog.length(g.pattern) - 1)))
$$;

-- in the vocabulary AND enabled (the caps of its row are enforced by an executor): the only operations an agent may request / an
-- approval may issue
CREATE FUNCTION hq.operation_enabled(p_op text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT p_op ~ '^[a-z][a-z0-9_.:-]{0,78}$' AND EXISTS (
    SELECT 1 FROM hq.grantable_operations g
     WHERE g.caps_enforced AND (g.pattern = p_op
        OR (pg_catalog.right(g.pattern, 1) = '*' AND pg_catalog.left(p_op, pg_catalog.length(g.pattern) - 1) = pg_catalog.left(g.pattern, pg_catalog.length(g.pattern) - 1))))
$$;

-- ── task trees: who may read what (owner decision 2026-12-02) ─────────────────────────────────────────────────────────────
-- Notes and artifacts are shared by TASK SCOPE, not by tenant: a row is readable by the task that wrote it and by the tasks of the same
-- parent / child CHAIN (its ancestors and descendants, never siblings or other trees) while the reader holds a live session binding to
-- such a task; and by the owner. Same trust domain only (an overseer's audit tree never mixes with TD-A work).
-- (round 4) both answer only for a tenant the caller may read (or the owner): otherwise empty / false, so a principal without access
-- learns nothing about another tenant's task ancestry.
CREATE FUNCTION hq.task_chain(p_tenant text, p_task uuid) RETURNS uuid[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  WITH RECURSIVE up(task_id, parent_task_id, depth) AS (
    SELECT t.task_id, t.parent_task_id, 1 FROM hq.tasks t
     WHERE t.tenant_id = p_tenant AND t.task_id = p_task AND hq.agent_can_access(p_tenant, 'read')
    UNION ALL
    SELECT t.task_id, t.parent_task_id, u.depth + 1 FROM hq.tasks t JOIN up u ON t.task_id = u.parent_task_id
     WHERE t.tenant_id = p_tenant AND u.depth < 8)
  SELECT coalesce(pg_catalog.array_agg(up.task_id), '{}'::uuid[]) FROM up
$$;

CREATE FUNCTION hq.task_related(p_tenant text, p_a uuid, p_b uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.agent_can_access(p_tenant, 'read')
     AND (p_a = p_b OR p_b = ANY (hq.task_chain(p_tenant, p_a)) OR p_a = ANY (hq.task_chain(p_tenant, p_b)))
$$;

-- the caller holds a LIVE binding (same rule as has_live_binding) to a task that is related to p_task
CREATE FUNCTION hq.task_scope_visible(p_tenant text, p_task uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_gateway_agent() AND EXISTS (
    SELECT 1 FROM hq.session_bindings b JOIN hq.tasks t ON t.tenant_id = b.tenant_id AND t.task_id = b.task_id
     WHERE b.agent_id = hq.current_agent() AND b.gateway = hq.current_gateway() AND b.tenant_id = p_tenant
       AND b.superseded_at IS NULL AND b.revoked_at IS NULL AND b.expires_at > pg_catalog.now()
       AND t.state NOT IN ('proposed', 'done', 'failed', 'cancelled') AND t.assignee = b.agent_id
       AND hq.agent_can_access(b.tenant_id, 'read')
       AND hq.task_related(p_tenant, b.task_id, p_task))
$$;

-- What the DLP check needs to see ACROSS tenants (all tenant ids / names, the owner's identifier markers and canaries), because the
-- caller's RLS shows an agent only its own tenants and a leak into ANOTHER tenant's name could not be detected otherwise. Returned
-- only to the API (owner or gateway-agent principal); the API never echoes a value or a foreign tenant id.
CREATE FUNCTION hq.dlp_reference() RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NOT (hq.is_owner() OR hq.is_gateway_agent()) THEN
    RAISE EXCEPTION 'dlp reference is for the owner and gateway agents' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN pg_catalog.jsonb_build_object(
    'tenants', coalesce((SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('tenant_id', t.tenant_id, 'display_name', t.display_name))
                           FROM hq.tenants t), '[]'::jsonb),
    'markers', coalesce((SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('tenant_id', m.tenant_id, 'kind', m.kind, 'value', m.value))
                           FROM hq.knowledge_leak_markers m), '[]'::jsonb));
END
$$;

INSERT INTO hq.limits (name, value) VALUES
  ('grant_requests_per_agent_per_hour', 10),
  ('grant_requests_per_agent_tenant_per_hour', 5),
  ('grant_requests_pending_per_agent', 5),
  ('artifact_puts_per_agent_per_hour', 60),
  ('artifact_task_bytes_max', 8388608),
  ('note_puts_per_agent_per_hour', 60),
  ('notes_per_tenant_gateway_max', 5000),            -- notes inside the 90-day served window, per (tenant, trust domain)
  ('notes_per_agent_tenant_max', 1000),              -- ... and per (agent, tenant): one agent cannot use the whole tenant quota
  ('dlp_refusals_per_agent_per_hour', 10),           -- secret / leak refusals; checked BEFORE the scan (review H: refusal oracle)
  ('dlp_refusals_per_agent_per_day', 25),
  ('dlp_leak_alert_per_agent_per_day', 3)            -- this many leak refusals in 24 h raise an owner alert event
ON CONFLICT (name) DO NOTHING;

-- ── DLP refusals: the throttle and the owner's view of probing ─────────────────────────────────────────────────────────
-- The scan (app/hq/dlp.py) answers every content refusal with ONE generic code, so the response does not say whether a name belongs
-- to another tenant. What remains is the yes / no of "stored or refused", so refusals are COUNTED: hq.dlp_gate() runs BEFORE the scan
-- and refuses (429) an agent with too many secret / leak refusals; hq.dlp_refusal_record() is written by the API on its own
-- connection BEFORE the refusal is answered (the refused request itself rolls back) and raises an owner alert when leak refusals pile up. The kind (secret / leak /
-- hidden) is visible to the owner only.
CREATE TABLE hq.dlp_refusals (
  refusal_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at         timestamptz NOT NULL DEFAULT now(),
  agent_id   text NOT NULL REFERENCES hq.agents(agent_id),
  gateway    text NOT NULL CHECK (gateway IN ('TD-A', 'TD-B')),
  tenant_id  text,
  route      text NOT NULL CHECK (route ~ '^[a-z0-9_]{1,60}$'),
  kind       text NOT NULL CHECK (kind IN ('secret', 'leak', 'hidden'))
);
CREATE INDEX dlp_refusals_by_agent_time ON hq.dlp_refusals (agent_id, at);
CREATE TRIGGER dlp_refusals_append_only BEFORE UPDATE OR DELETE ON hq.dlp_refusals FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER dlp_refusals_no_truncate BEFORE TRUNCATE ON hq.dlp_refusals FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

CREATE FUNCTION hq.dlp_gate() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_agent text := hq.current_agent();
  v_hour  integer;
  v_day   integer;
BEGIN
  IF NOT hq.is_gateway_agent() THEN
    RAISE EXCEPTION 'only gateway agents write scanned content' USING ERRCODE = 'insufficient_privilege';
  END IF;
  -- held until the end of the caller's transaction: one scan per agent at a time, and the refusal of the previous scan has been
  -- committed (by the API, on its own connection, before it answers) when the next gate counts. Parallel probes cannot all pass.
  PERFORM pg_catalog.pg_advisory_xact_lock(726202422, pg_catalog.hashtext(v_agent));
  v_hour := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'dlp_refusals_per_agent_per_hour'), 10);
  v_day  := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'dlp_refusals_per_agent_per_day'), 25);
  IF (SELECT pg_catalog.count(*) FROM hq.dlp_refusals r WHERE r.agent_id = v_agent AND r.kind IN ('secret', 'leak')
         AND r.at > pg_catalog.now() - interval '1 hour') >= v_hour
     OR (SELECT pg_catalog.count(*) FROM hq.dlp_refusals r WHERE r.agent_id = v_agent AND r.kind IN ('secret', 'leak')
         AND r.at > pg_catalog.now() - interval '1 day') >= v_day THEN
    RAISE EXCEPTION 'content refusal rate limit' USING ERRCODE = 'HQ429';
  END IF;
END
$$;

CREATE FUNCTION hq.dlp_refusal_record(p_route text, p_kind text, p_tenant text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_agent  text := hq.current_agent();
  v_tenant text := p_tenant;
  v_n      integer;
  v_alert  integer;
BEGIN
  IF NOT hq.is_gateway_agent() THEN
    RAISE EXCEPTION 'only gateway agents write scanned content' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_tenant IS NOT NULL AND NOT hq.agent_can_access(v_tenant, 'read') THEN
    v_tenant := NULL;
  END IF;
  INSERT INTO hq.dlp_refusals (agent_id, gateway, tenant_id, route, kind) VALUES (v_agent, hq.current_gateway(), v_tenant, p_route, p_kind);
  IF p_kind = 'leak' THEN
    v_alert := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'dlp_leak_alert_per_agent_per_day'), 3);
    SELECT pg_catalog.count(*) INTO v_n FROM hq.dlp_refusals r WHERE r.agent_id = v_agent AND r.kind = 'leak' AND r.at > pg_catalog.now() - interval '1 day';
    IF v_n = v_alert THEN
      PERFORM hq.audit_append('cp', NULL, v_agent, v_tenant, NULL, 'dlp.leak_alert', NULL, NULL, 'probe_suspected', NULL,
                              pg_catalog.jsonb_build_object('agent', v_agent, 'leak_refusals_24h', v_n, 'notify_owner', true));
    END IF;
  END IF;
END
$$;

-- ── hq__grant_request: pending requests the OWNER decides ────────────────────────────────────────────────────────────────
-- A request grants NOTHING: no hq.grants row exists until the owner approves (the approval creates an ordinary owner grant, scoped
-- to the one task, through the existing store.issue_grant path). Only TD-A task agents (not main: it grants directly; not the
-- overseers: they have no execution powers) create requests, from their live session binding.
CREATE TABLE hq.grant_requests (
  request_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id           text NOT NULL REFERENCES hq.tenants(tenant_id),
  task_id             uuid NOT NULL,
  agent_id            text NOT NULL REFERENCES hq.agents(agent_id) CHECK (agent_id NOT IN ('main', 'miyar', 'haseen')),
  operations          text[] NOT NULL CHECK (cardinality(operations) BETWEEN 1 AND 8 AND hq.ops_valid(operations)),
  reason              text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
  ttl_seconds         integer NOT NULL CHECK (ttl_seconds BETWEEN 60 AND 86400),
  idempotency_key     text NOT NULL CHECK (idempotency_key ~ '^[A-Za-z0-9_.:-]{8,128}$'),
  request_digest      text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
  status              text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'denied', 'expired')),
  requested_at        timestamptz NOT NULL DEFAULT now(),
  expires_at          timestamptz NOT NULL,
  decided_by          text CHECK (decided_by IS NULL OR decided_by ~ '^(owner|cp:expiry$)'),
  decided_at          timestamptz,
  decision_note       text CHECK (decision_note IS NULL OR length(decision_note) <= 300),
  grant_id            uuid,
  approved_operations text[],
  approved_ttl_seconds integer,
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  FOREIGN KEY (tenant_id, grant_id) REFERENCES hq.grants(tenant_id, grant_id),
  UNIQUE (tenant_id, agent_id, idempotency_key),
  CHECK (expires_at > requested_at AND expires_at <= requested_at + interval '24 hours'),
  CHECK (status = 'pending' OR (decided_by IS NOT NULL AND decided_at IS NOT NULL)),
  CHECK (status <> 'pending' OR (decided_by IS NULL AND decided_at IS NULL AND grant_id IS NULL)),
  CHECK ((status = 'approved') = (grant_id IS NOT NULL)),
  CHECK ((status = 'approved') = (approved_operations IS NOT NULL AND approved_ttl_seconds IS NOT NULL)),
  CHECK (status NOT IN ('approved', 'denied') OR decided_by ~ '^owner'),
  CHECK (status <> 'expired' OR decided_by = 'cp:expiry'),
  CHECK (approved_ttl_seconds IS NULL OR approved_ttl_seconds BETWEEN 60 AND ttl_seconds),
  CHECK (approved_operations IS NULL OR (approved_operations <@ operations AND hq.ops_valid(approved_operations)))
);
CREATE INDEX grant_requests_by_agent ON hq.grant_requests (agent_id, requested_at);
CREATE INDEX grant_requests_pending ON hq.grant_requests (status, expires_at) WHERE status = 'pending';

-- identity immutable; pending -> approved | denied (owner, before expiry); pending -> expired (anyone, only once expires_at has
-- passed: the sweep); decided requests are final; never deleted
CREATE FUNCTION hq.grant_requests_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'grant requests are never deleted' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (NEW.request_id, NEW.tenant_id, NEW.task_id, NEW.agent_id, NEW.operations, NEW.reason, NEW.ttl_seconds, NEW.idempotency_key,
      NEW.request_digest, NEW.requested_at, NEW.expires_at)
     IS DISTINCT FROM
     (OLD.request_id, OLD.tenant_id, OLD.task_id, OLD.agent_id, OLD.operations, OLD.reason, OLD.ttl_seconds, OLD.idempotency_key,
      OLD.request_digest, OLD.requested_at, OLD.expires_at) THEN
    RAISE EXCEPTION 'a grant request is immutable (only its decision changes)' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF OLD.status <> 'pending' THEN
    RAISE EXCEPTION 'a decided grant request is final' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'expired' THEN
    IF OLD.expires_at > pg_catalog.now() THEN
      RAISE EXCEPTION 'a grant request expires only after its expiry time' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.status IN ('approved', 'denied') THEN
    IF NOT hq.is_owner() THEN
      RAISE EXCEPTION 'only the owner decides a grant request' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.expires_at <= pg_catalog.now() THEN
      RAISE EXCEPTION 'grant request expired' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'illegal grant request transition % -> %', OLD.status, NEW.status USING ERRCODE = 'check_violation';
END
$$;
CREATE TRIGGER grant_requests_guard BEFORE UPDATE OR DELETE ON hq.grant_requests FOR EACH ROW EXECUTE FUNCTION hq.grant_requests_guard();
CREATE TRIGGER grant_requests_no_truncate BEFORE TRUNCATE ON hq.grant_requests FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

-- Expired pending requests become `expired`, each with its own audit event. Safe to call from any path (the routes call it first).
CREATE FUNCTION hq.grant_requests_sweep() RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  r hq.grant_requests%ROWTYPE;
  n integer := 0;
BEGIN
  FOR r IN SELECT * FROM hq.grant_requests x WHERE x.status = 'pending' AND x.expires_at <= pg_catalog.now()
            ORDER BY x.expires_at FOR UPDATE SKIP LOCKED LOOP
    UPDATE hq.grant_requests x SET status = 'expired', decided_by = 'cp:expiry', decided_at = pg_catalog.now() WHERE x.request_id = r.request_id;
    PERFORM hq.audit_append('cp', NULL, r.agent_id, r.tenant_id, r.task_id, 'grant_request.expire', NULL, NULL, 'expired', NULL,
                            pg_catalog.jsonb_build_object('request', r.request_id));
    n := n + 1;
  END LOOP;
  RETURN n;
END
$$;

-- The audit event is written HERE, in the same statement transaction as the row (review M: no created row without its event).
CREATE FUNCTION hq.grant_request_create(p_tenant text, p_task uuid, p_ops text[], p_reason text, p_ttl integer, p_key text, p_digest text)
RETURNS TABLE (request_id uuid, created boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_agent text := hq.current_agent();
  v_row   hq.grant_requests%ROWTYPE;
  v_limit integer;
  v_id    uuid;
  v_op    text;
BEGIN
  IF NOT hq.is_gateway_agent() OR hq.current_gateway() IS DISTINCT FROM 'TD-A' OR v_agent IN ('main', 'miyar', 'haseen') THEN
    RAISE EXCEPTION 'only TD-A task agents request grants' USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(726202413, pg_catalog.hashtext(v_agent));
  IF NOT hq.lock_live_binding(p_tenant, p_task) OR NOT hq.agent_can_access(p_tenant, 'draft') THEN
    RAISE EXCEPTION 'no live session binding for the task' USING ERRCODE = 'insufficient_privilege';
  END IF;
  FOREACH v_op IN ARRAY p_ops LOOP
    IF NOT hq.operation_grantable(v_op) THEN
      RAISE EXCEPTION 'operation not grantable' USING ERRCODE = 'HQ422';
    END IF;
    IF NOT hq.operation_enabled(v_op) THEN
      RAISE EXCEPTION 'operation caps not enforced' USING ERRCODE = 'HQ422';        -- in the vocabulary, but nothing enforces its caps yet
    END IF;
  END LOOP;
  PERFORM hq.grant_requests_sweep();
  SELECT * INTO v_row FROM hq.grant_requests r WHERE r.tenant_id = p_tenant AND r.agent_id = v_agent AND r.idempotency_key = p_key;
  IF FOUND THEN
    IF v_row.request_digest <> p_digest THEN
      RAISE EXCEPTION 'idempotency key reused with a different request' USING ERRCODE = 'HQ409';
    END IF;
    RETURN QUERY SELECT v_row.request_id, false;
    RETURN;
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'grant_requests_per_agent_per_hour'), 10);
  IF (SELECT pg_catalog.count(*) FROM hq.grant_requests r WHERE r.agent_id = v_agent AND r.requested_at > pg_catalog.now() - interval '1 hour') >= v_limit THEN
    RAISE EXCEPTION 'grant request rate limit' USING ERRCODE = 'HQ429';
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'grant_requests_per_agent_tenant_per_hour'), 5);
  IF (SELECT pg_catalog.count(*) FROM hq.grant_requests r WHERE r.agent_id = v_agent AND r.tenant_id = p_tenant
         AND r.requested_at > pg_catalog.now() - interval '1 hour') >= v_limit THEN
    RAISE EXCEPTION 'grant request rate limit for the tenant' USING ERRCODE = 'HQ429';
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'grant_requests_pending_per_agent'), 5);
  IF (SELECT pg_catalog.count(*) FROM hq.grant_requests r WHERE r.agent_id = v_agent AND r.status = 'pending') >= v_limit THEN
    RAISE EXCEPTION 'too many pending grant requests' USING ERRCODE = 'HQ429';
  END IF;
  INSERT INTO hq.grant_requests (tenant_id, task_id, agent_id, operations, reason, ttl_seconds, idempotency_key, request_digest, expires_at)
  VALUES (p_tenant, p_task, v_agent, p_ops, p_reason, p_ttl, p_key, p_digest, pg_catalog.now() + interval '24 hours')
  RETURNING grant_requests.request_id INTO v_id;
  PERFORM hq.audit_append('agent:' || v_agent, 'TD-A', v_agent, p_tenant, p_task, 'grant_request.create', NULL, p_digest, 'pending', NULL,
                          pg_catalog.jsonb_build_object('request', v_id, 'operations', pg_catalog.to_jsonb(p_ops), 'ttl', p_ttl, 'notify_owner', true));
  RETURN QUERY SELECT v_id, true;
END
$$;

ALTER TABLE hq.grant_requests ENABLE ROW LEVEL SECURITY;
CREATE POLICY grant_requests_read ON hq.grant_requests FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_gateway_agent() AND agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'read')));
CREATE POLICY grant_requests_owner_update ON hq.grant_requests FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());
GRANT SELECT ON hq.grant_requests TO safwan_app;       -- inserts only through hq.grant_request_create, expiry only through the sweep
GRANT UPDATE (status, decided_by, decided_at, decision_note, grant_id, approved_operations, approved_ttl_seconds)
  ON hq.grant_requests TO safwan_app;

-- ── hq__artifact_put: immutable, versioned, task-bound text artifacts ────────────────────────────────────────────────────
-- The control plane recomputes the sha256 of the stored text (CHECK), versions per (tenant, task, filename), and refuses any
-- change after insert (append-only trigger, no UPDATE / DELETE grant). Content is stored in the row (<= 256 KiB, text-like media
-- types only), so there is no file path anywhere and nothing to traverse.
CREATE TABLE hq.artifacts (
  tenant_id       text NOT NULL REFERENCES hq.tenants(tenant_id),
  artifact_id     uuid NOT NULL DEFAULT gen_random_uuid(),
  task_id         uuid NOT NULL,
  filename        text NOT NULL CHECK (filename ~ '^[a-z0-9][a-z0-9._-]{0,99}$' AND filename !~ '\.\.' AND filename !~ '\.$'),
  version         integer NOT NULL CHECK (version BETWEEN 1 AND 100),
  media_type      text NOT NULL CHECK (media_type IN ('text/plain', 'text/markdown', 'text/csv', 'application/json')),
  size_bytes      integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 262144),
  sha256          text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  content         text NOT NULL,
  agent_id        text NOT NULL REFERENCES hq.agents(agent_id),
  gateway         text NOT NULL CHECK (gateway IN ('TD-A', 'TD-B')),
  idempotency_key text NOT NULL CHECK (idempotency_key ~ '^[A-Za-z0-9_.:-]{8,128}$'),
  created_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, artifact_id),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  UNIQUE (tenant_id, task_id, filename, version),
  UNIQUE (tenant_id, task_id, agent_id, idempotency_key),
  CHECK (size_bytes = pg_catalog.octet_length(content)),
  CHECK (sha256 = pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(content, 'UTF8')), 'hex')),
  CHECK ((gateway = 'TD-B') = (agent_id IN ('miyar', 'haseen')))
);
CREATE INDEX artifacts_by_task ON hq.artifacts (tenant_id, task_id, filename, version);
CREATE INDEX artifacts_by_agent_time ON hq.artifacts (agent_id, created_at);
CREATE TRIGGER artifacts_append_only BEFORE UPDATE OR DELETE ON hq.artifacts FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER artifacts_no_truncate BEFORE TRUNCATE ON hq.artifacts FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

CREATE FUNCTION hq.artifact_put(p_tenant text, p_task uuid, p_filename text, p_media text, p_content text, p_sha text, p_key text)
RETURNS TABLE (artifact_id uuid, version integer, created boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_agent text := hq.current_agent();
  v_gw    text := hq.current_gateway();
  v_size  integer := pg_catalog.octet_length(p_content);
  v_row   hq.artifacts%ROWTYPE;
  v_ver   integer;
  v_limit integer;
  v_id    uuid;
BEGIN
  IF NOT hq.is_gateway_agent() THEN
    RAISE EXCEPTION 'only gateway agents write artifacts' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_size < 1 OR v_size > 262144 THEN
    RAISE EXCEPTION 'artifact size out of range' USING ERRCODE = 'HQ413';
  END IF;
  IF p_sha IS DISTINCT FROM pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_content, 'UTF8')), 'hex') THEN
    RAISE EXCEPTION 'artifact digest mismatch' USING ERRCODE = 'HQ422';
  END IF;
  -- lock order (all write definers): agent, then task / tenant scope, then the binding rows; the audit chain lock is always last
  PERFORM pg_catalog.pg_advisory_xact_lock(726202415, pg_catalog.hashtext(v_agent));
  PERFORM pg_catalog.pg_advisory_xact_lock(726202420, pg_catalog.hashtext(p_tenant || '|' || p_task::text));
  PERFORM pg_catalog.pg_advisory_xact_lock(726202416, pg_catalog.hashtext(p_tenant || '|' || p_task::text || '|' || p_filename));
  IF NOT hq.lock_live_binding(p_tenant, p_task)
     OR NOT hq.agent_can_access(p_tenant, CASE WHEN v_gw = 'TD-A' THEN 'draft' ELSE 'read' END) THEN
    RAISE EXCEPTION 'no live session binding for the task' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT * INTO v_row FROM hq.artifacts a WHERE a.tenant_id = p_tenant AND a.task_id = p_task AND a.agent_id = v_agent AND a.idempotency_key = p_key;
  IF FOUND THEN
    IF v_row.filename <> p_filename OR v_row.sha256 <> p_sha OR v_row.media_type <> p_media THEN
      RAISE EXCEPTION 'idempotency key reused with a different request' USING ERRCODE = 'HQ409';
    END IF;
    RETURN QUERY SELECT v_row.artifact_id, v_row.version, false;
    RETURN;
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'artifact_puts_per_agent_per_hour'), 60);
  IF (SELECT pg_catalog.count(*) FROM hq.artifacts a WHERE a.agent_id = v_agent AND a.created_at > pg_catalog.now() - interval '1 hour') >= v_limit THEN
    RAISE EXCEPTION 'artifact rate limit' USING ERRCODE = 'HQ429';
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'artifact_task_bytes_max'), 8388608);
  IF coalesce((SELECT pg_catalog.sum(a.size_bytes) FROM hq.artifacts a WHERE a.tenant_id = p_tenant AND a.task_id = p_task), 0) + v_size > v_limit THEN
    RAISE EXCEPTION 'task artifact quota exhausted' USING ERRCODE = 'HQ413';
  END IF;
  SELECT coalesce(pg_catalog.max(a.version), 0) + 1 INTO v_ver FROM hq.artifacts a
   WHERE a.tenant_id = p_tenant AND a.task_id = p_task AND a.filename = p_filename;
  IF v_ver > 100 THEN
    RAISE EXCEPTION 'artifact versions exhausted' USING ERRCODE = 'HQ413';
  END IF;
  IF v_ver = 1 AND (SELECT pg_catalog.count(DISTINCT a.filename) FROM hq.artifacts a WHERE a.tenant_id = p_tenant AND a.task_id = p_task) >= 100 THEN
    RAISE EXCEPTION 'too many artifact files for the task' USING ERRCODE = 'HQ413';
  END IF;
  INSERT INTO hq.artifacts (tenant_id, task_id, filename, version, media_type, size_bytes, sha256, content, agent_id, gateway, idempotency_key)
  VALUES (p_tenant, p_task, p_filename, v_ver, p_media, v_size, p_sha, p_content, v_agent, v_gw, p_key)
  RETURNING artifacts.artifact_id INTO v_id;
  -- the event carries the hash and sizes only: never the content
  PERFORM hq.audit_append('agent:' || v_agent, v_gw, v_agent, p_tenant, p_task, 'artifact.put', 'internal-write', p_sha, 'ok', NULL,
                          pg_catalog.jsonb_build_object('artifact', v_id, 'filename', p_filename, 'version', v_ver, 'bytes', v_size, 'media_type', p_media));
  RETURN QUERY SELECT v_id, v_ver, true;
END
$$;

ALTER TABLE hq.artifacts ENABLE ROW LEVEL SECURITY;
-- the owner, and agents whose live bound task is the writing task or in its parent / child chain, in the writer's trust domain
-- (never main, never another task of the tenant, never another tree)
CREATE POLICY artifacts_read ON hq.artifacts FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_gateway_agent() AND gateway = hq.current_gateway() AND hq.task_scope_visible(tenant_id, task_id)));
GRANT SELECT ON hq.artifacts TO safwan_app;            -- inserts only through hq.artifact_put; never UPDATE / DELETE

-- ── hq__note_put: append-only working notes of a tenant ──────────────────────────────────────────────────────────────────
-- Scoped to the TASK they were written in and its parent / child chain (not the whole tenant), readable by agents with a LIVE binding to
-- such a task AND in the SAME trust domain as the writer (an overseer's notes are never shown to TD-A agents, and TD-A notes are never shown to the overseers:
-- no side channel into or out of the independent oversight), and by the owner. Notes are NOT knowledge: there is no path from
-- here to hq.knowledge_records except an agent proposing a record itself (owner approval).
CREATE TABLE hq.notes (
  note_id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id       text NOT NULL REFERENCES hq.tenants(tenant_id),
  task_id         uuid NOT NULL,
  agent_id        text NOT NULL REFERENCES hq.agents(agent_id),
  gateway         text NOT NULL CHECK (gateway IN ('TD-A', 'TD-B')),
  title           text NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 120),
  content         text NOT NULL CHECK (length(btrim(content)) >= 1),
  size_bytes      integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 16384),
  sha256          text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  idempotency_key text NOT NULL CHECK (idempotency_key ~ '^[A-Za-z0-9_.:-]{8,128}$'),
  created_at      timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  UNIQUE (tenant_id, agent_id, idempotency_key),
  CHECK (size_bytes = pg_catalog.octet_length(content)),
  CHECK (sha256 = pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(content, 'UTF8')), 'hex')),
  CHECK ((gateway = 'TD-B') = (agent_id IN ('miyar', 'haseen')))
);
CREATE INDEX notes_by_tenant ON hq.notes (tenant_id, gateway, note_id DESC);
CREATE INDEX notes_by_agent_time ON hq.notes (agent_id, created_at);
CREATE TRIGGER notes_append_only BEFORE UPDATE OR DELETE ON hq.notes FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER notes_no_truncate BEFORE TRUNCATE ON hq.notes FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

CREATE FUNCTION hq.note_put(p_tenant text, p_task uuid, p_title text, p_content text, p_sha text, p_key text)
RETURNS TABLE (note_id bigint, created boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_agent text := hq.current_agent();
  v_gw    text := hq.current_gateway();
  v_size  integer := pg_catalog.octet_length(p_content);
  v_row   hq.notes%ROWTYPE;
  v_limit integer;
  v_id    bigint;
BEGIN
  IF NOT hq.is_gateway_agent() THEN
    RAISE EXCEPTION 'only gateway agents write notes' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_size < 1 OR v_size > 16384 THEN
    RAISE EXCEPTION 'note size out of range' USING ERRCODE = 'HQ413';
  END IF;
  IF p_sha IS DISTINCT FROM pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_content, 'UTF8')), 'hex') THEN
    RAISE EXCEPTION 'note digest mismatch' USING ERRCODE = 'HQ422';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(726202417, pg_catalog.hashtext(v_agent));
  PERFORM pg_catalog.pg_advisory_xact_lock(726202419, pg_catalog.hashtext(p_tenant || '|' || v_gw));      -- the tenant quota is counted under this lock
  IF NOT hq.lock_live_binding(p_tenant, p_task)
     OR NOT hq.agent_can_access(p_tenant, CASE WHEN v_gw = 'TD-A' THEN 'draft' ELSE 'read' END) THEN
    RAISE EXCEPTION 'no live session binding for the task' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT * INTO v_row FROM hq.notes n WHERE n.tenant_id = p_tenant AND n.agent_id = v_agent AND n.idempotency_key = p_key;
  IF FOUND THEN
    IF v_row.sha256 <> p_sha OR v_row.title <> p_title OR v_row.task_id <> p_task THEN
      RAISE EXCEPTION 'idempotency key reused with a different request' USING ERRCODE = 'HQ409';
    END IF;
    RETURN QUERY SELECT v_row.note_id, false;
    RETURN;
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'note_puts_per_agent_per_hour'), 60);
  IF (SELECT pg_catalog.count(*) FROM hq.notes n WHERE n.agent_id = v_agent AND n.created_at > pg_catalog.now() - interval '1 hour') >= v_limit THEN
    RAISE EXCEPTION 'note rate limit' USING ERRCODE = 'HQ429';
  END IF;
  -- quotas count only the 90-day window that agents are served (older notes cannot lock the tenant out), per agent AND per tenant
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'notes_per_agent_tenant_max'), 1000);
  IF (SELECT pg_catalog.count(*) FROM hq.notes n WHERE n.tenant_id = p_tenant AND n.agent_id = v_agent
         AND n.created_at > pg_catalog.now() - interval '90 days') >= v_limit THEN
    RAISE EXCEPTION 'agent note quota exhausted' USING ERRCODE = 'HQ413';
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'notes_per_tenant_gateway_max'), 5000);
  IF (SELECT pg_catalog.count(*) FROM hq.notes n WHERE n.tenant_id = p_tenant AND n.gateway = v_gw
         AND n.created_at > pg_catalog.now() - interval '90 days') >= v_limit THEN
    RAISE EXCEPTION 'tenant note quota exhausted' USING ERRCODE = 'HQ413';
  END IF;
  INSERT INTO hq.notes (tenant_id, task_id, agent_id, gateway, title, content, size_bytes, sha256, idempotency_key)
  VALUES (p_tenant, p_task, v_agent, v_gw, p_title, p_content, v_size, p_sha, p_key)
  RETURNING notes.note_id INTO v_id;
  PERFORM hq.audit_append('agent:' || v_agent, v_gw, v_agent, p_tenant, p_task, 'note.put', 'internal-write', p_sha, 'ok', NULL,
                          pg_catalog.jsonb_build_object('note', v_id, 'bytes', v_size, 'gateway', v_gw));
  RETURN QUERY SELECT v_id, true;
END
$$;

ALTER TABLE hq.notes ENABLE ROW LEVEL SECURITY;
CREATE POLICY notes_read ON hq.notes FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_gateway_agent() AND gateway = hq.current_gateway() AND hq.task_scope_visible(tenant_id, task_id)));
GRANT SELECT ON hq.notes TO safwan_app;                -- inserts only through hq.note_put; never UPDATE / DELETE

ALTER TABLE hq.dlp_refusals ENABLE ROW LEVEL SECURITY;
CREATE POLICY dlp_refusals_owner ON hq.dlp_refusals FOR SELECT TO safwan_app USING (hq.is_owner());
GRANT SELECT ON hq.dlp_refusals TO safwan_app;         -- inserts only through hq.dlp_refusal_record
ALTER TABLE hq.grantable_operations ENABLE ROW LEVEL SECURITY;
CREATE POLICY grantable_operations_read ON hq.grantable_operations FOR SELECT TO safwan_app USING (true);
GRANT SELECT ON hq.grantable_operations TO safwan_app;

-- ── privileges ───────────────────────────────────────────────────────────────────────────────────────────────────────────
REVOKE ALL ON FUNCTION hq.is_gateway_agent(), hq.has_live_binding(text, uuid), hq.lock_live_binding(text, uuid), hq.ops_valid(text[]),
  hq.operation_grantable(text), hq.operation_enabled(text), hq.task_chain(text, uuid), hq.task_related(text, uuid, uuid), hq.task_scope_visible(text, uuid),
  hq.dlp_reference(), hq.dlp_gate(), hq.dlp_refusal_record(text, text, text),
  hq.grant_requests_guard(), hq.grant_requests_sweep(),
  hq.grant_request_create(text, uuid, text[], text, integer, text, text),
  hq.artifact_put(text, uuid, text, text, text, text, text), hq.note_put(text, uuid, text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.is_gateway_agent(), hq.has_live_binding(text, uuid), hq.lock_live_binding(text, uuid), hq.ops_valid(text[]),
  hq.operation_grantable(text), hq.operation_enabled(text), hq.task_chain(text, uuid), hq.task_related(text, uuid, uuid), hq.task_scope_visible(text, uuid),
  hq.dlp_reference(), hq.dlp_gate(), hq.dlp_refusal_record(text, text, text), hq.grant_requests_sweep(),
  hq.grant_request_create(text, uuid, text[], text, integer, text, text),
  hq.artifact_put(text, uuid, text, text, text, text, text), hq.note_put(text, uuid, text, text, text, text) TO safwan_app;
