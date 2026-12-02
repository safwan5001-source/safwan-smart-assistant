-- HQ track 0013 (CP tools): the control-plane side of three agent tools that every shipped agent spec allow-lists but that had no
-- route: hq__grant_request (an agent ASKS the owner for a narrow, task-scoped permission), hq__artifact_put (versioned, immutable
-- task artifacts) and hq__note_put (append-only working notes). Design: docs/hq/CP_TOOLS_DESIGN.md.
-- Additive, HQ track only: 0001..0012 are applied files and are never edited. Same hardening as before: SECURITY DEFINER functions
-- pin search_path = pg_catalog, pg_temp, schema-qualify every relation and take identity ONLY from the verified principal settings
-- (hq.principal / hq.agent_id / hq.gateway), never from arguments. Nothing here is active by default: every table starts empty and
-- every route sits behind HQ_CONTROL_PLANE_ENABLED like the rest of the control plane.
--
-- Writes to the three new tables happen only through the definer functions below (no INSERT grant for the runtime role); artifacts
-- and notes are append-only (trigger + no UPDATE / DELETE grant); a grant request is mutable only by the owner's decision (or the
-- expiry sweep) and never deleted.
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role; `python -m app.hq.migrate rollback --confirm-drop-hq` drops the WHOLE track)
--   DROP TABLE IF EXISTS hq.grant_requests, hq.artifacts, hq.notes CASCADE;
--   DROP FUNCTION IF EXISTS hq.grant_request_create(text, uuid, text[], text, integer, text, text);
--   DROP FUNCTION IF EXISTS hq.grant_requests_sweep();
--   DROP FUNCTION IF EXISTS hq.artifact_put(text, uuid, text, text, text, text, text);
--   DROP FUNCTION IF EXISTS hq.note_put(text, uuid, text, text, text, text);
--   DROP FUNCTION IF EXISTS hq.dlp_reference();
--   DROP FUNCTION IF EXISTS hq.has_live_binding(text, uuid);
--   DROP FUNCTION IF EXISTS hq.is_gateway_agent();
--   DROP FUNCTION IF EXISTS hq.ops_valid(text[]);
--   DROP FUNCTION IF EXISTS hq.grant_requests_guard();
--   DELETE FROM hq.limits WHERE name IN ('grant_requests_per_agent_per_hour', 'grant_requests_pending_per_agent',
--     'artifact_puts_per_agent_per_hour', 'note_puts_per_agent_per_hour');
--   DELETE FROM hq.schema_migrations WHERE version = '0013';
-- ROLLBACK-END

-- ── helpers ───────────────────────────────────────────────────────────────────────────────────────────────────────────
-- a GATEWAY AGENT principal (not the owner, not the broker, not the dispatcher): hq.current_agent() also answers for the broker
CREATE FUNCTION hq.is_gateway_agent() RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT coalesce(pg_catalog.current_setting('hq.principal', true) = 'agent', false) $$;

-- the caller has a LIVE session binding (not superseded / revoked / expired; its task not finished and still assigned to the
-- agent; the agent still has access to the tenant) in the tenant, and for p_task when given. Same rule as the API's
-- store._LIVE_BINDING, re-asserted here so the definer functions below never rely on the API alone.
CREATE FUNCTION hq.has_live_binding(p_tenant text, p_task uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_gateway_agent() AND EXISTS (
    SELECT 1 FROM hq.session_bindings b JOIN hq.tasks t ON t.tenant_id = b.tenant_id AND t.task_id = b.task_id
     WHERE b.agent_id = hq.current_agent() AND b.gateway = hq.current_gateway()
       AND b.tenant_id = p_tenant AND (p_task IS NULL OR b.task_id = p_task)
       AND b.superseded_at IS NULL AND b.revoked_at IS NULL AND b.expires_at > pg_catalog.now()
       AND t.state NOT IN ('done', 'failed', 'cancelled') AND t.assignee = b.agent_id
       AND hq.agent_can_access(b.tenant_id, 'read'))
$$;

CREATE FUNCTION hq.ops_valid(p_ops text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT p_ops IS NOT NULL AND pg_catalog.cardinality(p_ops) >= 1 AND pg_catalog.array_position(p_ops, NULL::text) IS NULL
     AND (SELECT pg_catalog.count(*) = pg_catalog.count(DISTINCT o) AND pg_catalog.bool_and(o ~ '^[a-z][a-z0-9_.:-]{0,78}$')
            FROM pg_catalog.unnest(p_ops) AS o)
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
  ('grant_requests_pending_per_agent', 5),
  ('artifact_puts_per_agent_per_hour', 60),
  ('note_puts_per_agent_per_hour', 60)
ON CONFLICT (name) DO NOTHING;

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
BEGIN
  IF NOT hq.is_gateway_agent() OR hq.current_gateway() IS DISTINCT FROM 'TD-A' OR v_agent IN ('main', 'miyar', 'haseen') THEN
    RAISE EXCEPTION 'only TD-A task agents request grants' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT hq.has_live_binding(p_tenant, p_task) OR NOT hq.agent_can_access(p_tenant, 'draft') THEN
    RAISE EXCEPTION 'no live session binding for the task' USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(726202413, pg_catalog.hashtext(v_agent));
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
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'grant_requests_pending_per_agent'), 5);
  IF (SELECT pg_catalog.count(*) FROM hq.grant_requests r WHERE r.agent_id = v_agent AND r.status = 'pending') >= v_limit THEN
    RAISE EXCEPTION 'too many pending grant requests' USING ERRCODE = 'HQ429';
  END IF;
  INSERT INTO hq.grant_requests (tenant_id, task_id, agent_id, operations, reason, ttl_seconds, idempotency_key, request_digest, expires_at)
  VALUES (p_tenant, p_task, v_agent, p_ops, p_reason, p_ttl, p_key, p_digest, pg_catalog.now() + interval '24 hours')
  RETURNING grant_requests.request_id INTO v_id;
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
  IF NOT hq.has_live_binding(p_tenant, p_task)
     OR NOT hq.agent_can_access(p_tenant, CASE WHEN v_gw = 'TD-A' THEN 'draft' ELSE 'read' END) THEN
    RAISE EXCEPTION 'no live session binding for the task' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_size < 1 OR v_size > 262144 THEN
    RAISE EXCEPTION 'artifact size out of range' USING ERRCODE = 'HQ413';
  END IF;
  IF p_sha IS DISTINCT FROM pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_content, 'UTF8')), 'hex') THEN
    RAISE EXCEPTION 'artifact digest mismatch' USING ERRCODE = 'HQ422';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(726202415, pg_catalog.hashtext(v_agent));
  PERFORM pg_catalog.pg_advisory_xact_lock(726202416, pg_catalog.hashtext(p_tenant || '|' || p_task::text || '|' || p_filename));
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
  IF coalesce((SELECT pg_catalog.sum(a.size_bytes) FROM hq.artifacts a WHERE a.tenant_id = p_tenant AND a.task_id = p_task), 0) + v_size > 8388608 THEN
    RAISE EXCEPTION 'task artifact quota (8 MiB) exhausted' USING ERRCODE = 'HQ413';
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
  RETURN QUERY SELECT v_id, v_ver, true;
END
$$;

ALTER TABLE hq.artifacts ENABLE ROW LEVEL SECURITY;
-- the owner, and the agent the task is assigned to (never main, never another agent of the tenant)
CREATE POLICY artifacts_read ON hq.artifacts FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_gateway_agent() AND hq.agent_can_access(tenant_id, 'read')
                           AND EXISTS (SELECT 1 FROM hq.tasks t WHERE t.tenant_id = artifacts.tenant_id AND t.task_id = artifacts.task_id
                                                                  AND t.assignee = hq.current_agent())));
GRANT SELECT ON hq.artifacts TO safwan_app;            -- inserts only through hq.artifact_put; never UPDATE / DELETE

-- ── hq__note_put: append-only working notes of a tenant ──────────────────────────────────────────────────────────────────
-- Scoped to the tenant (and the task they were written in), readable by agents with a LIVE binding in that tenant AND in the SAME
-- trust domain as the writer (an overseer's notes are never shown to TD-A agents, and TD-A notes are never shown to the overseers:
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
  IF NOT hq.has_live_binding(p_tenant, p_task)
     OR NOT hq.agent_can_access(p_tenant, CASE WHEN v_gw = 'TD-A' THEN 'draft' ELSE 'read' END) THEN
    RAISE EXCEPTION 'no live session binding for the task' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_size < 1 OR v_size > 16384 THEN
    RAISE EXCEPTION 'note size out of range' USING ERRCODE = 'HQ413';
  END IF;
  IF p_sha IS DISTINCT FROM pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_content, 'UTF8')), 'hex') THEN
    RAISE EXCEPTION 'note digest mismatch' USING ERRCODE = 'HQ422';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(726202417, pg_catalog.hashtext(v_agent));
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
  IF (SELECT pg_catalog.count(*) FROM hq.notes n WHERE n.tenant_id = p_tenant AND n.gateway = v_gw) >= 5000 THEN
    RAISE EXCEPTION 'tenant note quota exhausted' USING ERRCODE = 'HQ413';
  END IF;
  INSERT INTO hq.notes (tenant_id, task_id, agent_id, gateway, title, content, size_bytes, sha256, idempotency_key)
  VALUES (p_tenant, p_task, v_agent, v_gw, p_title, p_content, v_size, p_sha, p_key)
  RETURNING notes.note_id INTO v_id;
  RETURN QUERY SELECT v_id, true;
END
$$;

ALTER TABLE hq.notes ENABLE ROW LEVEL SECURITY;
CREATE POLICY notes_read ON hq.notes FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_gateway_agent() AND gateway = hq.current_gateway() AND hq.has_live_binding(tenant_id, NULL)));
GRANT SELECT ON hq.notes TO safwan_app;                -- inserts only through hq.note_put; never UPDATE / DELETE

-- ── privileges ───────────────────────────────────────────────────────────────────────────────────────────────────────────
REVOKE ALL ON FUNCTION hq.is_gateway_agent(), hq.has_live_binding(text, uuid), hq.ops_valid(text[]), hq.dlp_reference(),
  hq.grant_requests_guard(), hq.grant_requests_sweep(),
  hq.grant_request_create(text, uuid, text[], text, integer, text, text),
  hq.artifact_put(text, uuid, text, text, text, text, text), hq.note_put(text, uuid, text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.is_gateway_agent(), hq.has_live_binding(text, uuid), hq.ops_valid(text[]), hq.dlp_reference(),
  hq.grant_requests_sweep(), hq.grant_request_create(text, uuid, text[], text, integer, text, text),
  hq.artifact_put(text, uuid, text, text, text, text, text), hq.note_put(text, uuid, text, text, text, text) TO safwan_app;
