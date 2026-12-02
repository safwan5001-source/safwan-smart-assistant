-- HQ track 0001: BASHT HQ control plane (LOCAL PROTOTYPE, behind HQ_CONTROL_PLANE_ENABLED, off by default).
--
-- This file belongs to the SEPARATE "hq" migration track (services/api/migrations_hq, version table hq.schema_migrations,
-- runner app/hq/migrate.py). It never adds files to services/api/migrations (the app track, which B4 owns from 0007 on), never
-- references a table in `public`, and nothing in `public` references `hq`: the whole track can be dropped (DROP SCHEMA hq CASCADE)
-- without touching app data. See docs/hq/HQ-CONTROL-PLANE-COORDINATION.md.
--
-- Security model (same as the app track): the API connects as a LOGIN that is a member of `safwan_app` (NOSUPERUSER,
-- NOBYPASSRLS). The verified principal (owner via the BFF signature, or a gateway TD-A/TD-B asserting an agentId) is put into
-- transaction-local settings hq.principal / hq.agent_id / hq.gateway; every business table carries tenant_id and row-level
-- security filters by the caller agent's tenant access. Append-only tables (audit_events, oversight_alerts, acks) have no
-- UPDATE/DELETE grant, a trigger refusing UPDATE/DELETE/TRUNCATE for every role, and rows are inserted only by SECURITY DEFINER
-- functions that compute the hash chain. Every SECURITY DEFINER function pins search_path = pg_catalog, pg_temp and
-- schema-qualifies every relation (same hardening as 0003).

REVOKE ALL ON SCHEMA hq FROM PUBLIC;
GRANT USAGE ON SCHEMA hq TO safwan_app;

-- ── principal (transaction-local settings, set by app/hq/db.py from the VERIFIED principal only) ─────────────────────────
CREATE FUNCTION hq.is_owner() RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT coalesce(pg_catalog.current_setting('hq.principal', true) = 'owner', false) $$;

CREATE FUNCTION hq.current_agent() RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT CASE WHEN pg_catalog.current_setting('hq.principal', true) = 'agent'
              THEN nullif(pg_catalog.current_setting('hq.agent_id', true), '') END
$$;

CREATE FUNCTION hq.current_gateway() RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT CASE WHEN pg_catalog.current_setting('hq.principal', true) = 'agent'
              THEN nullif(pg_catalog.current_setting('hq.gateway', true), '') END
$$;

-- The two independent-oversight agents. Hard-coded on purpose (also in CHECK constraints below): no registry edit can make
-- another agent an overseer or move an overseer into TD-A.
CREATE FUNCTION hq.is_overseer() RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT coalesce(hq.current_gateway() = 'TD-B' AND hq.current_agent() IN ('miyar', 'haseen'), false) $$;

-- ── tenancy ────────────────────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.tenants (
  tenant_id    text PRIMARY KEY CHECK (tenant_id ~ '^[a-z][a-z0-9-]{1,47}$'),
  display_name text NOT NULL CHECK (length(btrim(display_name)) BETWEEN 1 AND 100),
  sector       text CHECK (sector IS NULL OR length(sector) <= 60),
  status       text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended', 'archived')),
  data_region  text CHECK (data_region IS NULL OR length(data_region) <= 40),
  created_at   timestamptz NOT NULL DEFAULT now()
);

-- Registry: 15 institutional roles; runtime readiness separate from the role.
CREATE TABLE hq.agents (
  agent_id           text PRIMARY KEY CHECK (agent_id ~ '^[a-z][a-z0-9_-]{1,31}$' AND agent_id <> 'owner'),
  name_ar            text NOT NULL CHECK (length(btrim(name_ar)) BETWEEN 1 AND 60),
  name_en            text NOT NULL CHECK (length(btrim(name_en)) BETWEEN 1 AND 60),
  role               text NOT NULL CHECK (length(btrim(role)) BETWEEN 1 AND 120),
  trust_domain       text CHECK (trust_domain IN ('TD-A', 'TD-B')),
  readiness          text NOT NULL DEFAULT 'target'
                     CHECK (readiness IN ('target', 'lab', 'restricted', 'active', 'paused', 'degraded')),
  autonomy_declared  text CHECK (autonomy_declared IS NULL OR autonomy_declared ~ '^L[0-5]\+?$'),
  autonomy_effective text CHECK (autonomy_effective IS NULL OR autonomy_effective ~ '^L[0-5]\+?$'),
  model_family       text CHECK (model_family IS NULL OR length(model_family) <= 40),
  color              text CHECK (color IS NULL OR color ~ '^#[0-9a-f]{6}$'),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  -- the overseers live in TD-B, and ONLY the overseers live in TD-B
  CHECK (agent_id NOT IN ('miyar', 'haseen') OR trust_domain = 'TD-B'),
  CHECK (trust_domain IS DISTINCT FROM 'TD-B' OR agent_id IN ('miyar', 'haseen'))
);

INSERT INTO hq.agents (agent_id, name_ar, name_en, role, trust_domain, readiness, autonomy_declared, model_family, color) VALUES
  ('main',    'باشت',   'BASHT',   'Chief executive and coordinator',            'TD-A', 'active', 'L4', NULL,     '#d4a017'),
  ('mizan',   'ميزان',  'MIZAN',   'Finance and accounting (CFO)',               'TD-A', 'target', 'L3', 'gpt',    '#15803d'),
  ('miyar',   'معيار',  'MIYAR',   'Internal audit and quality (oversight)',     'TD-B', 'target', 'L3', 'claude', '#0891b2'),
  ('haseen',  'حصين',   'HASEEN',  'Information security (oversight)',           'TD-B', 'target', 'L3', 'claude', '#dc2626'),
  ('mimar',   'معمار',  'MIMAR',   'Architecture and engineering',               'TD-A', 'target', 'L3', 'claude', '#2563eb'),
  ('rawaj',   'رواج',   'RAWAJ',   'Marketing and growth (CMO)',                 'TD-A', 'target', 'L3', 'gpt',    '#db2777'),
  ('ibdaa',   'إبداع',  'IBDAA',   'Creative direction and media',               'TD-A', 'target', 'L3', 'gpt',    NULL),
  ('masar',   'مسار',   'MASAR',   'Operations and logistics (phase 2)',         NULL,   'target', NULL, NULL,     '#ea580c'),
  ('nasaq',   'نسق',    'NASAQ',   'Administration and organisation (phase 2)',  NULL,   'target', NULL, NULL,     '#7c3aed'),
  ('furas',   'فرص',    'FURAS',   'Business development and sales (phase 2)',   NULL,   'target', NULL, NULL,     '#ca8a04'),
  ('basira',  'بصيرة',  'BASIRA',  'Business intelligence and analytics (phase 2)', NULL, 'target', NULL, NULL,    '#0d9488'),
  ('rafid',   'رافد',   'RAFID',   'Procurement and supply (phase 2)',           NULL,   'target', NULL, NULL,     '#65a30d'),
  ('sanad',   'سند',    'SANAD',   'Legal affairs (phase 2)',                    NULL,   'target', NULL, NULL,     '#475569'),
  ('wisal',   'وصال',   'WISAL',   'Customer relations (phase 2, future TD-C)',  NULL,   'target', NULL, NULL,     '#e11d48'),
  ('kafaat',  'كفاءات', 'KAFAAT',  'Human resources (phase 2)',                  NULL,   'target', NULL, NULL,     '#9333ea');

CREATE TABLE hq.agent_tenant_access (
  agent_id   text NOT NULL REFERENCES hq.agents(agent_id),
  tenant_id  text NOT NULL REFERENCES hq.tenants(tenant_id),
  access     text NOT NULL CHECK (access IN ('read', 'draft', 'write')),
  granted_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (agent_id, tenant_id)
);

-- Tenant access of the CALLER (owner: every tenant). SECURITY DEFINER so RLS policies can consult the access table whatever the
-- caller may see of it. 'read' < 'draft' < 'write'.
CREATE FUNCTION hq.agent_can_access(p_tenant text, p_min text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_owner() OR EXISTS (
    SELECT 1 FROM hq.agent_tenant_access a
     WHERE a.agent_id = hq.current_agent() AND a.tenant_id = p_tenant
       AND (CASE a.access WHEN 'write' THEN 3 WHEN 'draft' THEN 2 ELSE 1 END)
           >= (CASE p_min WHEN 'write' THEN 3 WHEN 'draft' THEN 2 WHEN 'read' THEN 1 ELSE 99 END))
$$;

-- ── tasks & delegation ─────────────────────────────────────────────────────────────────────────────────────────────────
-- Keys are (tenant_id, id) and every reference carries tenant_id, so a row of one tenant can never point at a row of another,
-- and two tenants may hold objects with the same id, title or idempotency key without any collision or existence oracle.
CREATE TABLE hq.tasks (
  tenant_id        text NOT NULL REFERENCES hq.tenants(tenant_id),
  task_id          uuid NOT NULL DEFAULT gen_random_uuid(),
  project_id       uuid,
  title            text NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 300),
  assignee         text REFERENCES hq.agents(agent_id),
  created_by       text NOT NULL CHECK (created_by ~ '^(owner|agent:[a-z][a-z0-9_-]{1,31})$'),
  parent_task_id   uuid,
  idempotency_key  text NOT NULL CHECK (idempotency_key ~ '^[A-Za-z0-9_.:-]{8,128}$'),
  state            text NOT NULL CHECK (state IN ('proposed', 'queued', 'assigned', 'in_progress', 'awaiting_approval',
                                                  'effect_pending', 'effect_unknown', 'review', 'done', 'failed', 'blocked',
                                                  'escalated', 'cancelled')),
  effect_status    text CHECK (effect_status IN ('pending', 'confirmed', 'unknown', 'failed', 'not_found')),
  delegation_depth integer NOT NULL DEFAULT 1 CHECK (delegation_depth BETWEEN 1 AND 2),  -- 1 owner/main -> leader, 2 leader -> member
  due_at           timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, task_id),
  UNIQUE (tenant_id, idempotency_key),
  FOREIGN KEY (tenant_id, parent_task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (parent_task_id IS NULL OR parent_task_id <> task_id)
);
CREATE INDEX tasks_by_assignee ON hq.tasks (assignee, state);

CREATE FUNCTION hq.task_transition_allowed(p_from text, p_to text) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT (p_from, p_to) IN (
    ('proposed', 'queued'), ('proposed', 'assigned'), ('proposed', 'cancelled'),
    ('queued', 'assigned'), ('queued', 'blocked'), ('queued', 'cancelled'),
    ('assigned', 'in_progress'), ('assigned', 'blocked'), ('assigned', 'escalated'), ('assigned', 'cancelled'),
    ('in_progress', 'awaiting_approval'), ('in_progress', 'effect_pending'), ('in_progress', 'review'), ('in_progress', 'done'),
    ('in_progress', 'failed'), ('in_progress', 'blocked'), ('in_progress', 'escalated'), ('in_progress', 'cancelled'),
    ('awaiting_approval', 'in_progress'), ('awaiting_approval', 'effect_pending'), ('awaiting_approval', 'failed'),
    ('awaiting_approval', 'cancelled'),
    ('effect_pending', 'effect_unknown'), ('effect_pending', 'review'), ('effect_pending', 'done'), ('effect_pending', 'failed'),
    ('effect_pending', 'in_progress'),
    ('effect_unknown', 'review'), ('effect_unknown', 'done'), ('effect_unknown', 'failed'), ('effect_unknown', 'in_progress'),
    ('review', 'done'), ('review', 'in_progress'), ('review', 'failed'),
    ('blocked', 'queued'), ('blocked', 'assigned'), ('blocked', 'in_progress'), ('blocked', 'escalated'), ('blocked', 'cancelled'),
    ('escalated', 'queued'), ('escalated', 'assigned'), ('escalated', 'in_progress'), ('escalated', 'cancelled'))
$$;

-- Depth is derived, never trusted from input; the state machine is enforced for every role.
CREATE FUNCTION hq.tasks_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  parent_depth integer;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.parent_task_id IS NULL THEN
      NEW.delegation_depth := 1;
    ELSE
      SELECT t.delegation_depth INTO parent_depth FROM hq.tasks t
       WHERE t.tenant_id = NEW.tenant_id AND t.task_id = NEW.parent_task_id;
      IF NOT FOUND THEN
        RAISE EXCEPTION 'parent task not found' USING ERRCODE = 'foreign_key_violation';
      END IF;
      IF parent_depth >= 2 THEN
        RAISE EXCEPTION 'delegation depth exceeds 2' USING ERRCODE = 'check_violation';
      END IF;
      NEW.delegation_depth := parent_depth + 1;
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.state IS DISTINCT FROM OLD.state THEN
    IF NOT hq.task_transition_allowed(OLD.state, NEW.state) THEN
      RAISE EXCEPTION 'illegal task transition % -> %', OLD.state, NEW.state USING ERRCODE = 'check_violation';
    END IF;
    -- an unknown external effect must be reconciled before the task may move on (never "assume it failed")
    IF OLD.state = 'effect_unknown' AND EXISTS (
         SELECT 1 FROM hq.effects e WHERE e.tenant_id = NEW.tenant_id AND e.task_id = NEW.task_id AND e.state = 'unknown') THEN
      RAISE EXCEPTION 'task has an unreconciled unknown effect' USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END
$$;

CREATE TABLE hq.task_events (
  event_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id      text NOT NULL REFERENCES hq.tenants(tenant_id),
  task_id        uuid NOT NULL,
  actor          text NOT NULL CHECK (actor ~ '^(owner|agent:[a-z][a-z0-9_-]{1,31})$'),
  kind           text NOT NULL CHECK (kind ~ '^[a-z][a-z0-9_.]{1,40}$'),
  payload_digest text CHECK (payload_digest IS NULL OR payload_digest ~ '^[0-9a-f]{64}$'),
  detail         jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (pg_column_size(detail) <= 4096),
  at             timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id)
);
CREATE INDEX task_events_by_task ON hq.task_events (tenant_id, task_id, event_id);

-- ── grants (delegation of operations) ─────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.grants (
  tenant_id      text NOT NULL REFERENCES hq.tenants(tenant_id),
  grant_id       uuid NOT NULL DEFAULT gen_random_uuid(),
  grantor        text NOT NULL CHECK (grantor IN ('owner', 'agent:main')),
  grantee        text NOT NULL REFERENCES hq.agents(agent_id),
  task_ids       uuid[] NOT NULL DEFAULT '{}' CHECK (cardinality(task_ids) <= 50),
  operations     text[] NOT NULL CHECK (cardinality(operations) BETWEEN 1 AND 32),
  caps           jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(caps) = 'object' AND pg_column_size(caps) <= 2048),
  valid_from     timestamptz NOT NULL DEFAULT now(),
  valid_until    timestamptz NOT NULL,
  status         text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),  -- 'expired' is derived from valid_until
  revoked_reason text CHECK (revoked_reason IS NULL OR length(revoked_reason) <= 300),
  revoked_by     text,
  revoked_at     timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, grant_id),
  CHECK (valid_until > valid_from AND valid_until <= valid_from + interval '30 days'),
  CHECK (grantor <> 'agent:' || grantee),                        -- no self-grant
  CHECK (grantor = 'owner' OR valid_until <= valid_from + interval '24 hours'),
  CHECK ((status = 'revoked') = (revoked_at IS NOT NULL))
);
CREATE INDEX grants_by_grantee ON hq.grants (grantee, tenant_id) WHERE status = 'active';

CREATE FUNCTION hq.grants_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF OLD.status = 'revoked' THEN
    RAISE EXCEPTION 'grant revocation is irreversible' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;

-- ── approvals: owner-decided, bound to the payload digest, single use ─────────────────────────────────────────────────
CREATE TABLE hq.approvals (
  tenant_id      text NOT NULL REFERENCES hq.tenants(tenant_id),
  request_id     uuid NOT NULL DEFAULT gen_random_uuid(),
  task_id        uuid NOT NULL,
  agent_id       text NOT NULL REFERENCES hq.agents(agent_id),
  action         text NOT NULL CHECK (action ~ '^[a-z][a-z0-9_.:-]{1,79}$'),
  payload_digest text NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{64}$'),
  summary        jsonb NOT NULL CHECK (jsonb_typeof(summary) = 'object' AND pg_column_size(summary) <= 16384),
  status         text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'used')),
  decided_by     text,
  decided_at     timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  expires_at     timestamptz NOT NULL,
  used_at        timestamptz,
  PRIMARY KEY (tenant_id, request_id),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (expires_at > created_at AND expires_at <= created_at + interval '24 hours'),
  CHECK ((status = 'used') = (used_at IS NOT NULL)),
  CHECK (status NOT IN ('approved', 'denied', 'used') OR (decided_at IS NOT NULL AND decided_by ~ '^owner'))
);
CREATE UNIQUE INDEX approvals_one_pending ON hq.approvals (tenant_id, agent_id, task_id, action, payload_digest)
  WHERE status = 'pending';

CREATE FUNCTION hq.approvals_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.status = OLD.status THEN
    IF (NEW.decided_by, NEW.decided_at, NEW.used_at) IS DISTINCT FROM (OLD.decided_by, OLD.decided_at, OLD.used_at) THEN
      RAISE EXCEPTION 'approval decision fields change only with the status' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NOT ((OLD.status = 'pending' AND NEW.status IN ('approved', 'denied', 'expired'))
       OR (OLD.status = 'approved' AND NEW.status IN ('used', 'expired'))) THEN
    RAISE EXCEPTION 'illegal approval transition % -> %', OLD.status, NEW.status USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status IN ('approved', 'denied') AND NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the owner decides approvals' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.status IN ('approved', 'used') AND OLD.expires_at <= now() THEN
    RAISE EXCEPTION 'approval expired' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'used' AND hq.current_agent() IS DISTINCT FROM OLD.agent_id THEN
    RAISE EXCEPTION 'only the requesting agent consumes its approval' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$;

-- ── effects ledger: at-most-once external effects ──────────────────────────────────────────────────────────────────────
-- idempotency_key = sha256(agent_id|task_id|step|payload_digest), enforced HERE, so a caller cannot dodge deduplication by
-- inventing keys. UNIQUE (tenant_id, idempotency_key) makes a second reservation of the same effect impossible under any
-- concurrency. 'unknown' (crash / timeout / lease expiry) can ONLY leave through reconciliation: found -> confirmed, not_found ->
-- not_found; only failed / not_found may be retried (attempt + 1, at most 3).
CREATE TABLE hq.effects (
  tenant_id           text NOT NULL REFERENCES hq.tenants(tenant_id),
  effect_id           uuid NOT NULL DEFAULT gen_random_uuid(),
  idempotency_key     text NOT NULL,
  agent_id            text NOT NULL REFERENCES hq.agents(agent_id),
  task_id             uuid NOT NULL,
  step                text NOT NULL CHECK (step ~ '^[A-Za-z0-9_.:-]{1,80}$'),
  payload_digest      text NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{64}$'),
  approval_request_id uuid,
  state               text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'confirmed', 'unknown', 'failed', 'not_found')),
  attempt             integer NOT NULL DEFAULT 1 CHECK (attempt BETWEEN 1 AND 3),
  effect_ref          text CHECK (effect_ref IS NULL OR effect_ref ~ '^[A-Za-z0-9_.:/#@+=-]{1,200}$'),
  last_error          text CHECK (last_error IS NULL OR length(last_error) <= 200),
  reconcile_result    text CHECK (reconcile_result IN ('found', 'not_found')),
  reconciled_by       text,
  reconciled_at       timestamptz,
  lease_until         timestamptz NOT NULL DEFAULT now() + interval '10 minutes',
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, effect_id),
  UNIQUE (tenant_id, idempotency_key),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (idempotency_key = encode(sha256(convert_to(agent_id || '|' || task_id::text || '|' || step || '|' || payload_digest, 'UTF8')), 'hex')),
  CHECK (state <> 'confirmed' OR effect_ref IS NOT NULL),
  CHECK (state <> 'not_found' OR (reconcile_result = 'not_found' AND reconciled_by IS NOT NULL))
);

CREATE FUNCTION hq.effects_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.state <> 'pending' OR NEW.attempt <> 1 THEN
      RAISE EXCEPTION 'an effect is reserved as pending, attempt 1' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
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
       (OLD.state = 'pending'   AND NEW.state IN ('confirmed', 'unknown', 'failed'))
    OR (OLD.state = 'unknown'   AND NEW.state = 'confirmed' AND NEW.reconcile_result = 'found' AND NEW.reconciled_by IS NOT NULL)
    OR (OLD.state = 'unknown'   AND NEW.state = 'not_found' AND NEW.reconcile_result = 'not_found' AND NEW.reconciled_by IS NOT NULL)
    OR (OLD.state IN ('failed', 'not_found') AND NEW.state = 'pending' AND NEW.attempt = OLD.attempt + 1)) THEN
    RAISE EXCEPTION 'illegal effect transition % -> %', OLD.state, NEW.state USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.reconciled_by IS DISTINCT FROM OLD.reconciled_by AND NEW.reconciled_by IS NOT NULL AND NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the reconciler (owner) reconciles an unknown effect' USING ERRCODE = 'insufficient_privilege';
  END IF;
  NEW.updated_at := now();
  RETURN NEW;
END
$$;

-- ── cost: budgets + usage ──────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.budgets (
  budget_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  scope_kind text NOT NULL CHECK (scope_kind IN ('global', 'agent')),
  agent_id   text REFERENCES hq.agents(agent_id),
  period     text NOT NULL CHECK (period IN ('day', 'month')),
  cap_usd    numeric(12, 4) NOT NULL CHECK (cap_usd > 0 AND cap_usd < 1000000),
  updated_by text NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK ((scope_kind = 'global') = (agent_id IS NULL)),
  UNIQUE NULLS NOT DISTINCT (scope_kind, agent_id, period)
);

CREATE TABLE hq.usage_samples (
  tenant_id          text NOT NULL REFERENCES hq.tenants(tenant_id),
  sample_id          bigint GENERATED ALWAYS AS IDENTITY,
  agent_id           text NOT NULL REFERENCES hq.agents(agent_id),
  task_id            uuid,
  at                 timestamptz NOT NULL DEFAULT now(),
  tokens_in          bigint NOT NULL DEFAULT 0 CHECK (tokens_in >= 0),
  tokens_out         bigint NOT NULL DEFAULT 0 CHECK (tokens_out >= 0),
  tokens_cached      bigint NOT NULL DEFAULT 0 CHECK (tokens_cached >= 0),
  tokens_cache_write bigint NOT NULL DEFAULT 0 CHECK (tokens_cache_write >= 0),
  cost_usd           numeric(12, 6) NOT NULL CHECK (cost_usd >= 0 AND cost_usd < 10000),
  recorded_by        text NOT NULL,
  PRIMARY KEY (tenant_id, sample_id),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id)
);
CREATE INDEX usage_by_agent_time ON hq.usage_samples (agent_id, at);
CREATE INDEX usage_by_time ON hq.usage_samples (at);

-- Kill switch: '*' (everything), 'agent:<id>', 'tenant:<id>'.
CREATE TABLE hq.kill_switch (
  scope  text PRIMARY KEY CHECK (scope = '*' OR scope ~ '^(agent|tenant):[a-z][a-z0-9_-]{1,47}$'),
  active boolean NOT NULL,
  reason text CHECK (reason IS NULL OR length(reason) <= 300),
  set_by text NOT NULL,
  at     timestamptz NOT NULL DEFAULT now()
);

-- ── knowledge library (L1 global vs L3 tenant) ─────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.knowledge_records (
  pk          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  record_id   uuid NOT NULL DEFAULT gen_random_uuid(),
  scope_kind  text NOT NULL CHECK (scope_kind IN ('global', 'tenant')),
  tenant_id   text REFERENCES hq.tenants(tenant_id),
  domain      text NOT NULL CHECK (domain ~ '^[a-z][a-z0-9_.-]{1,40}$'),
  title       text NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 300),
  body        text NOT NULL CHECK (length(body) BETWEEN 1 AND 20000),
  source      text NOT NULL CHECK (length(source) BETWEEN 1 AND 300),
  confidence  text NOT NULL CHECK (confidence IN ('low', 'medium', 'high')),
  sensitivity text NOT NULL CHECK (sensitivity IN ('public', 'internal', 'confidential', 'restricted')),
  version     integer NOT NULL DEFAULT 1 CHECK (version >= 1),
  status      text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'approved', 'retired')),
  proposed_by text NOT NULL,
  approved_by text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  CHECK ((scope_kind = 'global') = (tenant_id IS NULL)),
  CHECK (status <> 'approved' OR approved_by ~ '^owner'),
  UNIQUE NULLS NOT DISTINCT (tenant_id, record_id)
);

-- ── append-only hash chains ────────────────────────────────────────────────────────────────────────────────────────────
CREATE FUNCTION hq.append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END
$$;

CREATE TABLE hq.audit_events (
  seq           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at            timestamptz NOT NULL DEFAULT now(),
  actor         text NOT NULL,
  gateway       text,
  agent_id      text,
  tenant_id     text,
  task_id       uuid,
  action        text NOT NULL CHECK (action ~ '^[a-z][a-z0-9_.:-]{1,79}$'),
  risk          text,
  params_digest text,
  outcome       text NOT NULL CHECK (length(outcome) BETWEEN 1 AND 60),
  effect_id     uuid,
  detail        jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (pg_column_size(detail) <= 4096),
  prev_hash     bytea CHECK (prev_hash IS NULL OR octet_length(prev_hash) = 32),
  hash          bytea NOT NULL CHECK (octet_length(hash) = 32)
);

CREATE TABLE hq.oversight_alerts (
  seq           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  alert_id      uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  kind          text NOT NULL CHECK (kind IN ('finding', 'hold_placed', 'hold_lifted', 'hold_expired')),
  source_agent  text NOT NULL CHECK (source_agent IN ('miyar', 'haseen')),
  severity      text NOT NULL CHECK (severity IN ('info', 'low', 'medium', 'high', 'critical')),
  finding       text NOT NULL CHECK (length(finding) BETWEEN 1 AND 4000),
  evidence_refs jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(evidence_refs) = 'array' AND pg_column_size(evidence_refs) <= 8192),
  tenant_id     text,
  hold_id       uuid,
  notify_owner  boolean NOT NULL,
  at            timestamptz NOT NULL DEFAULT now(),
  prev_hash     bytea CHECK (prev_hash IS NULL OR octet_length(prev_hash) = 32),
  hash          bytea NOT NULL CHECK (octet_length(hash) = 32)
);

-- Owner acknowledgement is a separate append-only record (the alert itself is never updated).
CREATE TABLE hq.oversight_alert_acks (
  alert_id uuid PRIMARY KEY REFERENCES hq.oversight_alerts(alert_id),
  acked_by text NOT NULL CHECK (acked_by ~ '^owner'),
  acked_at timestamptz NOT NULL DEFAULT now()
);

-- Canonical row encodings. jsonb text output is deterministic for equal values; timestamps are hashed as integer microseconds
-- since the epoch so DateStyle / TimeZone settings cannot change a hash.
CREATE FUNCTION hq.audit_row_hash(p_prev bytea, p_seq bigint, p_at timestamptz, p_actor text, p_gateway text, p_agent text,
                                  p_tenant text, p_task uuid, p_action text, p_risk text, p_digest text, p_outcome text,
                                  p_effect uuid, p_detail jsonb) RETURNS bytea
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT pg_catalog.sha256(coalesce(p_prev, '\x'::bytea) || pg_catalog.convert_to(pg_catalog.jsonb_build_array(
    'hq-audit-v1', p_seq, (extract(epoch FROM p_at) * 1000000)::bigint, p_actor, p_gateway, p_agent, p_tenant,
    p_task, p_action, p_risk, p_digest, p_outcome, p_effect, p_detail)::text, 'UTF8'))
$$;

CREATE FUNCTION hq.alert_row_hash(p_prev bytea, p_seq bigint, p_alert uuid, p_kind text, p_source text, p_severity text,
                                  p_finding text, p_evidence jsonb, p_tenant text, p_hold uuid, p_notify boolean,
                                  p_at timestamptz) RETURNS bytea
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$
  SELECT pg_catalog.sha256(coalesce(p_prev, '\x'::bytea) || pg_catalog.convert_to(pg_catalog.jsonb_build_array(
    'hq-alert-v1', p_seq, p_alert, p_kind, p_source, p_severity, p_finding, p_evidence, p_tenant, p_hold, p_notify,
    (extract(epoch FROM p_at) * 1000000)::bigint)::text, 'UTF8'))
$$;

CREATE FUNCTION hq.audit_append(p_actor text, p_gateway text, p_agent text, p_tenant text, p_task uuid, p_action text,
                                p_risk text, p_digest text, p_outcome text, p_effect uuid, p_detail jsonb) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_prev bytea;
  v_seq  bigint;
  v_at   timestamptz := pg_catalog.now();
BEGIN
  IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'audit_append requires READ COMMITTED (the chain head must be read after the lock)';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(7262024201);
  SELECT a.hash INTO v_prev FROM hq.audit_events a ORDER BY a.seq DESC LIMIT 1;
  v_seq := pg_catalog.nextval(pg_catalog.pg_get_serial_sequence('hq.audit_events', 'seq')::regclass);
  INSERT INTO hq.audit_events (seq, at, actor, gateway, agent_id, tenant_id, task_id, action, risk, params_digest, outcome,
                               effect_id, detail, prev_hash, hash)
  OVERRIDING SYSTEM VALUE
  VALUES (v_seq, v_at, p_actor, p_gateway, p_agent, p_tenant, p_task, p_action, p_risk, p_digest, p_outcome, p_effect,
          coalesce(p_detail, '{}'::jsonb), v_prev,
          hq.audit_row_hash(v_prev, v_seq, v_at, p_actor, p_gateway, p_agent, p_tenant, p_task, p_action, p_risk, p_digest,
                            p_outcome, p_effect, coalesce(p_detail, '{}'::jsonb)));
  RETURN v_seq;
END
$$;

-- Internal: the ONLY writer of oversight_alerts. Not executable by the runtime role; reached through raise_finding (overseer
-- findings) and the hold functions (hold_placed / hold_lifted / hold_expired), which all run as the owner.
CREATE FUNCTION hq.alert_insert(p_kind text, p_source text, p_severity text, p_finding text, p_evidence jsonb, p_tenant text,
                                p_hold uuid, p_notify boolean) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_prev  bytea;
  v_seq   bigint;
  v_alert uuid := pg_catalog.gen_random_uuid();
  v_at    timestamptz := pg_catalog.now();
  v_ev    jsonb := coalesce(p_evidence, '[]'::jsonb);
BEGIN
  IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'alert_insert requires READ COMMITTED';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(7262024202);
  SELECT a.hash INTO v_prev FROM hq.oversight_alerts a ORDER BY a.seq DESC LIMIT 1;
  v_seq := pg_catalog.nextval(pg_catalog.pg_get_serial_sequence('hq.oversight_alerts', 'seq')::regclass);
  INSERT INTO hq.oversight_alerts (seq, alert_id, kind, source_agent, severity, finding, evidence_refs, tenant_id, hold_id,
                                   notify_owner, at, prev_hash, hash)
  OVERRIDING SYSTEM VALUE
  VALUES (v_seq, v_alert, p_kind, p_source, p_severity, p_finding, v_ev, p_tenant, p_hold, p_notify, v_at, v_prev,
          hq.alert_row_hash(v_prev, v_seq, v_alert, p_kind, p_source, p_severity, p_finding, v_ev, p_tenant, p_hold, p_notify, v_at));
  RETURN v_alert;
END
$$;

-- hq__oversight_alert: a finding raised by miyar/haseen (TD-B principal only), always flagged for direct owner notification.
CREATE FUNCTION hq.raise_finding(p_severity text, p_finding text, p_evidence jsonb, p_tenant text) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NOT hq.is_overseer() THEN
    RAISE EXCEPTION 'only miyar/haseen (TD-B) raise oversight findings' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_tenant IS NOT NULL AND NOT hq.agent_can_access(p_tenant, 'read') THEN
    RAISE EXCEPTION 'finding tenant not accessible' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN hq.alert_insert('finding', hq.current_agent(), p_severity, p_finding, p_evidence, p_tenant, NULL, true);
END
$$;

-- Recompute both chains from the first row. Detects edited rows, deleted rows (broken link) and re-ordered rows. It cannot by
-- itself detect removal of the newest rows: the owner keeps the head (seq + hash) out of band (see the coordination doc).
CREATE FUNCTION hq.audit_verify() RETURNS TABLE (ok boolean, rows_checked bigint, first_bad_seq bigint, head_seq bigint, head_hash text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  r      record;
  v_prev bytea := NULL;
  v_n    bigint := 0;
BEGIN
  IF NOT (hq.is_owner() OR hq.is_overseer()) THEN
    RAISE EXCEPTION 'audit verification is for the owner and the overseers' USING ERRCODE = 'insufficient_privilege';
  END IF;
  FOR r IN SELECT * FROM hq.audit_events ORDER BY seq LOOP
    v_n := v_n + 1;
    IF r.prev_hash IS DISTINCT FROM v_prev OR r.hash IS DISTINCT FROM hq.audit_row_hash(
         r.prev_hash, r.seq, r.at, r.actor, r.gateway, r.agent_id, r.tenant_id, r.task_id, r.action, r.risk, r.params_digest,
         r.outcome, r.effect_id, r.detail) THEN
      RETURN QUERY SELECT false, v_n, r.seq, NULL::bigint, NULL::text;
      RETURN;
    END IF;
    v_prev := r.hash;
  END LOOP;
  RETURN QUERY SELECT true, v_n, NULL::bigint, (SELECT max(a.seq) FROM hq.audit_events a), pg_catalog.encode(v_prev, 'hex');
END
$$;

CREATE FUNCTION hq.alerts_verify() RETURNS TABLE (ok boolean, rows_checked bigint, first_bad_seq bigint, head_seq bigint, head_hash text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  r      record;
  v_prev bytea := NULL;
  v_n    bigint := 0;
BEGIN
  IF NOT (hq.is_owner() OR hq.is_overseer()) THEN
    RAISE EXCEPTION 'alert verification is for the owner and the overseers' USING ERRCODE = 'insufficient_privilege';
  END IF;
  FOR r IN SELECT * FROM hq.oversight_alerts ORDER BY seq LOOP
    v_n := v_n + 1;
    IF r.prev_hash IS DISTINCT FROM v_prev OR r.hash IS DISTINCT FROM hq.alert_row_hash(
         r.prev_hash, r.seq, r.alert_id, r.kind, r.source_agent, r.severity, r.finding, r.evidence_refs, r.tenant_id, r.hold_id,
         r.notify_owner, r.at) THEN
      RETURN QUERY SELECT false, v_n, r.seq, NULL::bigint, NULL::text;
      RETURN;
    END IF;
    v_prev := r.hash;
  END LOOP;
  RETURN QUERY SELECT true, v_n, NULL::bigint, (SELECT max(a.seq) FROM hq.oversight_alerts a), pg_catalog.encode(v_prev, 'hex');
END
$$;

-- ── oversight precautionary holds ──────────────────────────────────────────────────────────────────────────────────────
-- A hold PAUSES effectful actions in its scope (checked by hq.preflight and by every effect reservation). It grants nothing.
-- Placed only by miyar/haseen through the TD-B gateway; lifted only by the owner, or it expires at its TTL (default 4 h,
-- max 24 h) with an alert. Targets are a task, an executing agent or a tenant: never the owner (not an agent, and holds never
-- apply to owner-principal actions), never a TD-B agent.
CREATE TABLE hq.oversight_holds (
  hold_id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  scope_kind        text NOT NULL CHECK (scope_kind IN ('task', 'agent', 'tenant')),
  tenant_id         text REFERENCES hq.tenants(tenant_id),
  task_id           uuid,
  agent_id          text REFERENCES hq.agents(agent_id),
  source_agent      text NOT NULL CHECK (source_agent IN ('miyar', 'haseen')),
  source_gateway    text NOT NULL CHECK (source_gateway = 'TD-B'),
  reason            text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 2000),
  evidence_refs     jsonb NOT NULL CHECK (jsonb_typeof(evidence_refs) = 'array' AND jsonb_array_length(evidence_refs) BETWEEN 1 AND 20
                                          AND pg_column_size(evidence_refs) <= 8192),
  created_at        timestamptz NOT NULL DEFAULT now(),
  expires_at        timestamptz NOT NULL,
  alert_id          uuid NOT NULL,
  notify_owner      boolean NOT NULL DEFAULT true CHECK (notify_owner),
  lifted_at         timestamptz,
  lifted_by         text CHECK (lifted_by IS NULL OR lifted_by ~ '^owner'),
  lift_reason       text CHECK (lift_reason IS NULL OR length(lift_reason) <= 500),
  expiry_alerted_at timestamptz,
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (expires_at > created_at AND expires_at <= created_at + interval '24 hours'),
  CHECK ((scope_kind = 'task'   AND tenant_id IS NOT NULL AND task_id IS NOT NULL AND agent_id IS NULL)
      OR (scope_kind = 'agent'  AND agent_id IS NOT NULL AND task_id IS NULL AND tenant_id IS NULL)
      OR (scope_kind = 'tenant' AND tenant_id IS NOT NULL AND task_id IS NULL AND agent_id IS NULL)),
  CHECK (agent_id IS NULL OR agent_id NOT IN ('miyar', 'haseen')),
  CHECK ((lifted_at IS NULL) = (lifted_by IS NULL))
);
CREATE INDEX holds_by_source ON hq.oversight_holds (source_agent, created_at);

-- Only the two definer functions below change a hold, and only these columns, once.
CREATE FUNCTION hq.holds_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'holds are never deleted' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (NEW.hold_id, NEW.scope_kind, NEW.tenant_id, NEW.task_id, NEW.agent_id, NEW.source_agent, NEW.source_gateway, NEW.reason,
      NEW.evidence_refs, NEW.created_at, NEW.expires_at, NEW.alert_id, NEW.notify_owner)
     IS DISTINCT FROM
     (OLD.hold_id, OLD.scope_kind, OLD.tenant_id, OLD.task_id, OLD.agent_id, OLD.source_agent, OLD.source_gateway, OLD.reason,
      OLD.evidence_refs, OLD.created_at, OLD.expires_at, OLD.alert_id, OLD.notify_owner) THEN
    RAISE EXCEPTION 'a hold is immutable (no extension, no retargeting)' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF OLD.lifted_at IS NOT NULL AND NEW.lifted_at IS DISTINCT FROM OLD.lifted_at THEN
    RAISE EXCEPTION 'a lifted hold stays lifted' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.expiry_alerted_at IS NOT NULL AND NEW.expiry_alerted_at IS DISTINCT FROM OLD.expiry_alerted_at THEN
    RAISE EXCEPTION 'expiry already alerted' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;

CREATE FUNCTION hq.place_hold(p_scope text, p_tenant text, p_task uuid, p_agent text, p_reason text, p_evidence jsonb,
                              p_ttl_seconds integer) RETURNS TABLE (hold_id uuid, alert_id uuid, expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_source text := hq.current_agent();
  v_ttl    integer := coalesce(p_ttl_seconds, 14400);
  v_hold   uuid := pg_catalog.gen_random_uuid();
  v_alert  uuid;
  v_exp    timestamptz;
  v_scope_tenant text;
BEGIN
  -- identity comes from the verified principal (transaction settings), never from arguments
  IF NOT hq.is_overseer() THEN
    RAISE EXCEPTION 'only miyar/haseen through the TD-B gateway place holds' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM hq.agents a WHERE a.agent_id = v_source AND a.trust_domain = 'TD-B') THEN
    RAISE EXCEPTION 'source agent is not registered in TD-B' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_ttl < 60 OR v_ttl > 86400 THEN
    RAISE EXCEPTION 'hold ttl must be between 60 s and 24 h' USING ERRCODE = 'HQ422';
  END IF;
  IF p_scope = 'agent' THEN
    IF NOT EXISTS (SELECT 1 FROM hq.agents a WHERE a.agent_id = p_agent) OR p_agent IN ('miyar', 'haseen') THEN
      RAISE EXCEPTION 'hold target agent not allowed' USING ERRCODE = 'HQ422';
    END IF;
  ELSIF p_scope IN ('task', 'tenant') THEN
    v_scope_tenant := p_tenant;
    IF NOT hq.agent_can_access(p_tenant, 'read') THEN
      RAISE EXCEPTION 'hold target tenant not accessible' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF p_scope = 'task' AND NOT EXISTS (SELECT 1 FROM hq.tasks t WHERE t.tenant_id = p_tenant AND t.task_id = p_task) THEN
      RAISE EXCEPTION 'hold target task not found' USING ERRCODE = 'HQ422';
    END IF;
  ELSE
    RAISE EXCEPTION 'hold scope must be task, agent or tenant' USING ERRCODE = 'HQ422';
  END IF;
  -- rate limit, serialised per source agent: 6 holds per rolling hour, 20 active at once
  PERFORM pg_catalog.pg_advisory_xact_lock(726202403, pg_catalog.hashtext(v_source));
  IF (SELECT count(*) FROM hq.oversight_holds h WHERE h.source_agent = v_source AND h.created_at > pg_catalog.now() - interval '1 hour') >= 6
     OR (SELECT count(*) FROM hq.oversight_holds h WHERE h.source_agent = v_source AND h.lifted_at IS NULL
                                                    AND h.expires_at > pg_catalog.now()) >= 20 THEN
    RAISE EXCEPTION 'hold rate limit' USING ERRCODE = 'HQ429';
  END IF;
  v_exp := pg_catalog.now() + pg_catalog.make_interval(secs => v_ttl::double precision);
  v_alert := hq.alert_insert('hold_placed', v_source, 'high', p_reason, p_evidence, v_scope_tenant, v_hold, true);
  INSERT INTO hq.oversight_holds (hold_id, scope_kind, tenant_id, task_id, agent_id, source_agent, source_gateway, reason,
                                  evidence_refs, expires_at, alert_id)
  VALUES (v_hold, p_scope, CASE WHEN p_scope = 'agent' THEN NULL ELSE p_tenant END, CASE WHEN p_scope = 'task' THEN p_task END,
          CASE WHEN p_scope = 'agent' THEN p_agent END, v_source, 'TD-B', p_reason, p_evidence, v_exp, v_alert);
  RETURN QUERY SELECT v_hold, v_alert, v_exp;
END
$$;

CREATE FUNCTION hq.lift_hold(p_hold uuid, p_owner_ref text, p_reason text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  h hq.oversight_holds%ROWTYPE;
BEGIN
  IF NOT hq.is_owner() OR p_owner_ref IS NULL OR p_owner_ref !~ '^owner' THEN
    RAISE EXCEPTION 'only the owner lifts a hold' USING ERRCODE = 'insufficient_privilege';
  END IF;
  UPDATE hq.oversight_holds o SET lifted_at = pg_catalog.now(), lifted_by = p_owner_ref, lift_reason = p_reason
   WHERE o.hold_id = p_hold AND o.lifted_at IS NULL AND o.expires_at > pg_catalog.now()
  RETURNING o.* INTO h;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  PERFORM hq.alert_insert('hold_lifted', h.source_agent, 'info', coalesce(p_reason, 'lifted by the owner'),
                          '[]'::jsonb, h.tenant_id, h.hold_id, false);
  RETURN true;
END
$$;

-- Expired, never-lifted holds get exactly one 'hold_expired' alert flagged for the owner. Safe to call from any path.
CREATE FUNCTION hq.sweep_expired_holds() RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  h hq.oversight_holds%ROWTYPE;
  n integer := 0;
BEGIN
  FOR h IN SELECT * FROM hq.oversight_holds o
            WHERE o.expires_at <= pg_catalog.now() AND o.lifted_at IS NULL AND o.expiry_alerted_at IS NULL
            ORDER BY o.expires_at FOR UPDATE SKIP LOCKED LOOP
    PERFORM hq.alert_insert('hold_expired', h.source_agent, 'medium', 'precautionary hold expired at its TTL without an owner decision',
                            '[]'::jsonb, h.tenant_id, h.hold_id, true);
    UPDATE hq.oversight_holds o SET expiry_alerted_at = pg_catalog.now() WHERE o.hold_id = h.hold_id;
    n := n + 1;
  END LOOP;
  RETURN n;
END
$$;

-- ── budget status and the effect preflight (what the basht-hq plugin / broker asks before any effectful action) ─────────
CREATE FUNCTION hq.budget_status(p_agent text) RETURNS TABLE (scope_kind text, agent_id text, period text, cap_usd numeric, spent_usd numeric)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
BEGIN
  IF NOT (hq.is_owner() OR hq.current_agent() = p_agent) THEN
    RAISE EXCEPTION 'budget status of another agent' USING ERRCODE = 'insufficient_privilege';
  END IF;
  -- periods are UTC calendar days / months
  RETURN QUERY
  SELECT b.scope_kind, b.agent_id, b.period, b.cap_usd::numeric,
         coalesce((SELECT sum(u.cost_usd) FROM hq.usage_samples u
                    WHERE (b.scope_kind = 'global' OR u.agent_id = b.agent_id)
                      AND u.at >= pg_catalog.date_trunc(b.period, pg_catalog.now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'), 0)::numeric
    FROM hq.budgets b
   WHERE b.scope_kind = 'global' OR b.agent_id = p_agent
   ORDER BY b.scope_kind, b.period;
END
$$;

CREATE FUNCTION hq.preflight(p_agent text, p_tenant text, p_task uuid) RETURNS text[]
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  reasons text[] := '{}';
  v_ready text;
BEGIN
  IF NOT (hq.is_owner() OR hq.current_agent() = p_agent) THEN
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

-- ── triggers ───────────────────────────────────────────────────────────────────────────────────────────────────────────
CREATE TRIGGER tasks_guard BEFORE INSERT OR UPDATE ON hq.tasks FOR EACH ROW EXECUTE FUNCTION hq.tasks_guard();
CREATE TRIGGER grants_guard BEFORE UPDATE ON hq.grants FOR EACH ROW EXECUTE FUNCTION hq.grants_guard();
CREATE TRIGGER approvals_guard BEFORE UPDATE ON hq.approvals FOR EACH ROW EXECUTE FUNCTION hq.approvals_guard();
CREATE TRIGGER effects_guard BEFORE INSERT OR UPDATE ON hq.effects FOR EACH ROW EXECUTE FUNCTION hq.effects_guard();
CREATE TRIGGER holds_guard BEFORE UPDATE OR DELETE ON hq.oversight_holds FOR EACH ROW EXECUTE FUNCTION hq.holds_guard();
CREATE TRIGGER audit_events_append_only BEFORE UPDATE OR DELETE ON hq.audit_events FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON hq.audit_events FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER alerts_append_only BEFORE UPDATE OR DELETE ON hq.oversight_alerts FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER alerts_no_truncate BEFORE TRUNCATE ON hq.oversight_alerts FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER acks_append_only BEFORE UPDATE OR DELETE ON hq.oversight_alert_acks FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER task_events_append_only BEFORE UPDATE OR DELETE ON hq.task_events FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER usage_append_only BEFORE UPDATE OR DELETE ON hq.usage_samples FOR EACH ROW EXECUTE FUNCTION hq.append_only();

-- ── row-level security (ENABLE, not FORCE: the SECURITY DEFINER functions above read across scopes as the owner) ──────────
ALTER TABLE hq.tenants ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenants_read ON hq.tenants FOR SELECT TO safwan_app USING (hq.agent_can_access(tenant_id, 'read'));
CREATE POLICY tenants_owner_insert ON hq.tenants FOR INSERT TO safwan_app WITH CHECK (hq.is_owner());
CREATE POLICY tenants_owner_update ON hq.tenants FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.agents ENABLE ROW LEVEL SECURITY;
CREATE POLICY agents_read ON hq.agents FOR SELECT TO safwan_app USING (hq.is_owner() OR hq.current_agent() IS NOT NULL);
CREATE POLICY agents_owner_update ON hq.agents FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.agent_tenant_access ENABLE ROW LEVEL SECURITY;
CREATE POLICY access_read ON hq.agent_tenant_access FOR SELECT TO safwan_app USING (hq.is_owner() OR agent_id = hq.current_agent());
CREATE POLICY access_owner_write ON hq.agent_tenant_access FOR ALL TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.tasks ENABLE ROW LEVEL SECURITY;
CREATE POLICY tasks_read ON hq.tasks FOR SELECT TO safwan_app USING (hq.agent_can_access(tenant_id, 'read'));
CREATE POLICY tasks_insert ON hq.tasks FOR INSERT TO safwan_app WITH CHECK (hq.agent_can_access(tenant_id, 'draft'));
CREATE POLICY tasks_update ON hq.tasks FOR UPDATE TO safwan_app
  USING (hq.agent_can_access(tenant_id, 'draft')) WITH CHECK (hq.agent_can_access(tenant_id, 'draft'));

ALTER TABLE hq.task_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY task_events_read ON hq.task_events FOR SELECT TO safwan_app USING (hq.agent_can_access(tenant_id, 'read'));
CREATE POLICY task_events_insert ON hq.task_events FOR INSERT TO safwan_app WITH CHECK (hq.agent_can_access(tenant_id, 'read'));

ALTER TABLE hq.grants ENABLE ROW LEVEL SECURITY;
CREATE POLICY grants_read ON hq.grants FOR SELECT TO safwan_app
  USING (hq.is_owner() OR ((grantee = hq.current_agent() OR (hq.current_agent() = 'main' AND grantor = 'agent:main'))
                           AND hq.agent_can_access(tenant_id, 'read')));
CREATE POLICY grants_insert ON hq.grants FOR INSERT TO safwan_app
  WITH CHECK (hq.is_owner() OR (hq.current_agent() = 'main' AND grantor = 'agent:main' AND hq.agent_can_access(tenant_id, 'write')));
CREATE POLICY grants_revoke ON hq.grants FOR UPDATE TO safwan_app
  USING (hq.is_owner() OR (hq.current_agent() = 'main' AND grantor = 'agent:main'))
  WITH CHECK (hq.is_owner() OR (hq.current_agent() = 'main' AND grantor = 'agent:main'));

ALTER TABLE hq.approvals ENABLE ROW LEVEL SECURITY;
CREATE POLICY approvals_read ON hq.approvals FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'read')));
CREATE POLICY approvals_insert ON hq.approvals FOR INSERT TO safwan_app
  WITH CHECK (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'write'));
CREATE POLICY approvals_update ON hq.approvals FOR UPDATE TO safwan_app
  USING (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'write')))
  WITH CHECK (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'write')));

ALTER TABLE hq.effects ENABLE ROW LEVEL SECURITY;
CREATE POLICY effects_read ON hq.effects FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'read')));
CREATE POLICY effects_insert ON hq.effects FOR INSERT TO safwan_app
  WITH CHECK (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'write'));
CREATE POLICY effects_update ON hq.effects FOR UPDATE TO safwan_app
  USING (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'write')))
  WITH CHECK (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'write')));

ALTER TABLE hq.budgets ENABLE ROW LEVEL SECURITY;
CREATE POLICY budgets_owner ON hq.budgets FOR ALL TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.usage_samples ENABLE ROW LEVEL SECURITY;
CREATE POLICY usage_read ON hq.usage_samples FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'read')));
CREATE POLICY usage_insert ON hq.usage_samples FOR INSERT TO safwan_app
  WITH CHECK (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'read')));

ALTER TABLE hq.kill_switch ENABLE ROW LEVEL SECURITY;
CREATE POLICY kill_switch_owner ON hq.kill_switch FOR ALL TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.knowledge_records ENABLE ROW LEVEL SECURITY;
CREATE POLICY knowledge_read ON hq.knowledge_records FOR SELECT TO safwan_app
  USING (hq.is_owner()
         OR (scope_kind = 'global' AND (status = 'approved' OR proposed_by = 'agent:' || hq.current_agent()))
         OR (scope_kind = 'tenant' AND hq.agent_can_access(tenant_id, 'read')
             AND (status = 'approved' OR proposed_by = 'agent:' || hq.current_agent())));
CREATE POLICY knowledge_propose ON hq.knowledge_records FOR INSERT TO safwan_app
  WITH CHECK (hq.is_owner() OR (status = 'proposed' AND proposed_by = 'agent:' || hq.current_agent()
                                AND (scope_kind = 'global' OR hq.agent_can_access(tenant_id, 'draft'))));
CREATE POLICY knowledge_owner_update ON hq.knowledge_records FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.oversight_holds ENABLE ROW LEVEL SECURITY;
CREATE POLICY holds_read ON hq.oversight_holds FOR SELECT TO safwan_app USING (hq.is_owner() OR hq.is_overseer());

ALTER TABLE hq.oversight_alerts ENABLE ROW LEVEL SECURITY;
CREATE POLICY alerts_read ON hq.oversight_alerts FOR SELECT TO safwan_app USING (hq.is_owner() OR hq.is_overseer());

ALTER TABLE hq.oversight_alert_acks ENABLE ROW LEVEL SECURITY;
CREATE POLICY acks_read ON hq.oversight_alert_acks FOR SELECT TO safwan_app USING (hq.is_owner() OR hq.is_overseer());
CREATE POLICY acks_owner_insert ON hq.oversight_alert_acks FOR INSERT TO safwan_app WITH CHECK (hq.is_owner());

ALTER TABLE hq.audit_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY audit_read ON hq.audit_events FOR SELECT TO safwan_app USING (hq.is_owner() OR hq.is_overseer());

-- ── grants to the runtime role (least privilege; column-level UPDATE; never UPDATE/DELETE on append-only tables) ─────────
GRANT SELECT, INSERT ON hq.tenants TO safwan_app;
GRANT UPDATE (display_name, status) ON hq.tenants TO safwan_app;
GRANT SELECT ON hq.agents TO safwan_app;
GRANT UPDATE (readiness, autonomy_effective, updated_at) ON hq.agents TO safwan_app;
GRANT SELECT, INSERT, DELETE ON hq.agent_tenant_access TO safwan_app;
GRANT UPDATE (access) ON hq.agent_tenant_access TO safwan_app;
GRANT SELECT, INSERT ON hq.tasks TO safwan_app;
GRANT UPDATE (state, assignee, effect_status, updated_at) ON hq.tasks TO safwan_app;
GRANT SELECT, INSERT ON hq.task_events TO safwan_app;
GRANT SELECT, INSERT ON hq.grants TO safwan_app;
GRANT UPDATE (status, revoked_reason, revoked_by, revoked_at) ON hq.grants TO safwan_app;
GRANT SELECT, INSERT ON hq.approvals TO safwan_app;
GRANT UPDATE (status, decided_by, decided_at, used_at) ON hq.approvals TO safwan_app;
GRANT SELECT, INSERT ON hq.effects TO safwan_app;
GRANT UPDATE (state, attempt, effect_ref, last_error, reconcile_result, reconciled_by, reconciled_at, lease_until, updated_at)
  ON hq.effects TO safwan_app;
GRANT SELECT, INSERT ON hq.budgets TO safwan_app;
GRANT UPDATE (cap_usd, updated_by, updated_at) ON hq.budgets TO safwan_app;
GRANT SELECT, INSERT ON hq.usage_samples TO safwan_app;
GRANT SELECT, INSERT ON hq.kill_switch TO safwan_app;
GRANT UPDATE (active, reason, set_by, at) ON hq.kill_switch TO safwan_app;
GRANT SELECT, INSERT ON hq.knowledge_records TO safwan_app;
GRANT UPDATE (status, approved_by, version) ON hq.knowledge_records TO safwan_app;
GRANT SELECT ON hq.oversight_holds TO safwan_app;            -- writes only through place_hold / lift_hold / sweep
GRANT SELECT ON hq.oversight_alerts TO safwan_app;           -- writes only through alert_insert (raise_finding, hold functions)
GRANT SELECT, INSERT ON hq.oversight_alert_acks TO safwan_app;
GRANT SELECT ON hq.audit_events TO safwan_app;               -- writes only through audit_append

-- functions: nothing for PUBLIC, explicit EXECUTE for the runtime role
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA hq FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.is_owner(), hq.current_agent(), hq.current_gateway(), hq.is_overseer(),
  hq.agent_can_access(text, text), hq.task_transition_allowed(text, text),
  hq.audit_append(text, text, text, text, uuid, text, text, text, text, uuid, jsonb),
  hq.raise_finding(text, text, jsonb, text),
  hq.audit_verify(), hq.alerts_verify(),
  hq.place_hold(text, text, uuid, text, text, jsonb, integer), hq.lift_hold(uuid, text, text), hq.sweep_expired_holds(),
  hq.budget_status(text), hq.preflight(text, text, uuid)
  TO safwan_app;
