-- HQ track 0018 (CP tools, round 5: two owner decisions; docs/hq/CP_TOOLS_DESIGN.md section 14).
--   (1) replaces open decision 11: BASHT (`main`) MAY create top-level tasks (no parent), within its approved permissions, and the hourly
--       counter of round 4 is NOT the only brake. Every task main creates is MAIN-ROOTED (`origin = 'main_top_level'` without a parent,
--       `'main_top_level_tree'` under one), unless it is an owner-gated cross-tenant proposal or its parent is a live task the OWNER created
--       (computed by the trigger below, never taken from input, immutable). The DATABASE (trigger hq.tasks_main_creation_guard, which binds
--       every INSERT, whatever route or raw SQL) requires for EVERY task main creates: the round-4 global counter
--       (`main_task_creations_per_hour`, same advisory lock as the API's store.main_creation_gate) and no kill switch / oversight hold on
--       main, the tenant or the parent; for a main-rooted one also WRITE access to the target tenant, fewer than `open_max` open
--       (non-terminal) main-rooted tasks of main in the tenant and fewer than `per_hour` created in the last hour (hq.top_level_caps: per
--       tenant, else the '*' row; default 10 open / 5 per hour; 0 = revoked; no row at all = 0, fail closed). For every principal: a parent
--       must not be proposed (for main's work not finished either), `created_by` must be the inserting principal, `created_at` is the
--       database clock and the transaction must be READ COMMITTED. An AFTER INSERT trigger writes the owner's digest event for every task
--       main creates (`task.main_top_level` when main-rooted, `task.main_created` otherwise). An exact replay of an
--       existing idempotency key is never refused here. DLP of the free text is the API's (not in the database).
--       Caps are owner-editable through hq.set_top_level_caps (owner principal only); the runtime role has SELECT only on the table.
--   (2) replaces open decision 3: notes and artifacts stay ISOLATED by default (task chain, same trust domain). A writer may SHARE a row
--       explicitly with `share_task_id` = its own task or one of its ancestors (same tenant, same trust domain: the target's assignee, if
--       any, is in the writer's trust domain). A shared row is visible to the whole subtree of that task (siblings under a common parent),
--       never across trees, tenants or trust domains. Stored immutably on the row (append-only trigger, no UPDATE grant), audited,
--       enforced in RLS (hq.task_scope_visible(tenant, task, share)) and in the write definers (new signatures of hq.note_put /
--       hq.artifact_put; the old signatures stay but are no longer executable by the runtime role).
-- 0001..0017 are not edited. The RLS policies artifacts_read / notes_read of 0013 are replaced (their 0013 text is restored by the
-- rollback block below).
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role; `python -m app.hq.migrate rollback --confirm-drop-hq` drops the WHOLE track)
--   DROP POLICY IF EXISTS artifacts_read ON hq.artifacts;
--   CREATE POLICY artifacts_read ON hq.artifacts FOR SELECT TO safwan_app
--     USING (hq.is_owner() OR (hq.is_gateway_agent() AND gateway = hq.current_gateway() AND hq.task_scope_visible(tenant_id, task_id)));
--   DROP POLICY IF EXISTS notes_read ON hq.notes;
--   CREATE POLICY notes_read ON hq.notes FOR SELECT TO safwan_app
--     USING (hq.is_owner() OR (hq.is_gateway_agent() AND gateway = hq.current_gateway() AND hq.task_scope_visible(tenant_id, task_id)));
--   DROP FUNCTION IF EXISTS hq.note_put(text, uuid, text, text, text, text, uuid);
--   DROP FUNCTION IF EXISTS hq.artifact_put(text, uuid, text, text, text, text, text, uuid);
--   DROP FUNCTION IF EXISTS hq.task_scope_visible(text, uuid, uuid);
--   DROP FUNCTION IF EXISTS hq.share_target_valid(text, uuid, uuid);
--   GRANT EXECUTE ON FUNCTION hq.artifact_put(text, uuid, text, text, text, text, text), hq.note_put(text, uuid, text, text, text, text) TO safwan_app;
--   ALTER TABLE hq.notes DROP COLUMN IF EXISTS share_task_id;
--   ALTER TABLE hq.artifacts DROP COLUMN IF EXISTS share_task_id;
--   DROP POLICY IF EXISTS task_dispatches_insert ON hq.task_dispatches;
--   CREATE POLICY task_dispatches_insert ON hq.task_dispatches FOR INSERT TO safwan_app
--     WITH CHECK (NOT hq.is_broker() AND (hq.is_owner() OR (hq.current_agent() = 'main' AND hq.current_gateway() = 'TD-A'
--                 AND requested_by = 'agent:main' AND hq.agent_can_access(tenant_id, 'draft'))));
--   DROP FUNCTION IF EXISTS hq.task_chain_blocker(text, uuid);
--   DROP TRIGGER IF EXISTS tasks_main_creation_digest ON hq.tasks;
--   DROP FUNCTION IF EXISTS hq.tasks_main_creation_digest();
--   DROP TRIGGER IF EXISTS tasks_main_creation_guard ON hq.tasks;
--   DROP FUNCTION IF EXISTS hq.tasks_main_creation_guard();
--   DROP FUNCTION IF EXISTS hq.main_creation_held(text, uuid);
--   DROP FUNCTION IF EXISTS hq.set_top_level_caps(text, integer, integer);
--   DROP FUNCTION IF EXISTS hq.top_level_caps_of(text);
--   DROP TABLE IF EXISTS hq.top_level_caps;
--   DROP INDEX IF EXISTS hq.tasks_main_rooted;
--   DROP INDEX IF EXISTS hq.tasks_by_creator_time;
--   ALTER TABLE hq.tasks DROP COLUMN IF EXISTS origin;
--   DELETE FROM hq.schema_migrations WHERE version = '0018';
-- ROLLBACK-END

-- ══ (1) top-level tasks of main ══════════════════════════════════════════════════════════════════════════════════════════
ALTER TABLE hq.tasks ADD COLUMN origin text CHECK (origin IS NULL OR origin IN ('main_top_level', 'main_top_level_tree'));

-- upgrade of a database with tasks: backfill `origin` with the rule of the trigger below BEFORE the guard (origin immutable) exists, so
-- main's earlier tasks count against the caps and work under them is flagged. Depth is at most 2 (0001): (1) main's parentless tasks that
-- are not owner-gated proposals; (2) a child of a main-rooted task (any creator), or a child main created under any parent but a task the
-- OWNER created outside a main-rooted tree. The UPDATE triggers (updated_at, oversight / audit guards) are bypassed for this one data fix.
ALTER TABLE hq.tasks DISABLE TRIGGER USER;
UPDATE hq.tasks SET origin = 'main_top_level'
 WHERE created_by = 'agent:main' AND parent_task_id IS NULL AND owner_gate IS NULL;
UPDATE hq.tasks c SET origin = 'main_top_level_tree'
  FROM hq.tasks p
 WHERE p.tenant_id = c.tenant_id AND p.task_id = c.parent_task_id
   AND (p.origin IS NOT NULL OR (c.created_by = 'agent:main' AND NOT (p.created_by = 'owner' AND p.origin IS NULL)));
ALTER TABLE hq.tasks ENABLE TRIGGER USER;
CREATE INDEX tasks_by_creator_time ON hq.tasks (created_by, created_at);
CREATE INDEX tasks_main_rooted ON hq.tasks (tenant_id, created_at) WHERE origin IS NOT NULL AND created_by = 'agent:main';

-- the caps per target tenant ('*' = every tenant without a row of its own). 0 = revoked. Owner-editable (hq.set_top_level_caps);
-- the runtime role reads it only.
CREATE TABLE hq.top_level_caps (
  scope      text PRIMARY KEY CHECK (scope = '*' OR scope ~ '^[a-z][a-z0-9-]{1,47}$'),
  open_max   integer NOT NULL CHECK (open_max BETWEEN 0 AND 1000),
  per_hour   integer NOT NULL CHECK (per_hour BETWEEN 0 AND 1000),
  updated_by text NOT NULL DEFAULT 'migration' CHECK (updated_by ~ '^(migration|owner.*)$'),
  updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO hq.top_level_caps (scope, open_max, per_hour) VALUES ('*', 10, 5) ON CONFLICT (scope) DO NOTHING;
ALTER TABLE hq.top_level_caps ENABLE ROW LEVEL SECURITY;
-- the owner reads every row; main the '*' row and the rows of tenants it may read; no other principal reads any
CREATE POLICY top_level_caps_read ON hq.top_level_caps FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_gateway_agent() AND hq.current_agent() = 'main' AND hq.current_gateway() = 'TD-A'
                           AND (scope = '*' OR hq.agent_can_access(scope, 'read'))));
GRANT SELECT ON hq.top_level_caps TO safwan_app;

-- the caps that apply to a tenant: its own row, else '*', else 0 / 0 (fail closed). SECURITY INVOKER: the caller's read policy applies
-- (the triggers below run it as the table owner)
CREATE FUNCTION hq.top_level_caps_of(p_tenant text) RETURNS TABLE (open_max integer, per_hour integer)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT coalesce(x.open_max, 0), coalesce(x.per_hour, 0)
    FROM (SELECT 1) one
    LEFT JOIN LATERAL (SELECT c.open_max, c.per_hour FROM hq.top_level_caps c WHERE c.scope IN (p_tenant, '*')
                        ORDER BY (c.scope = '*') LIMIT 1) x ON true
$$;

-- the owner sets (or revokes with 0 / 0) the caps of one tenant or of '*'; the API writes the audit event in the same transaction
CREATE FUNCTION hq.set_top_level_caps(p_scope text, p_open integer, p_hour integer) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the owner sets top-level caps' USING ERRCODE = 'insufficient_privilege';
  END IF;
  INSERT INTO hq.top_level_caps (scope, open_max, per_hour, updated_by, updated_at)
  VALUES (p_scope, p_open, p_hour, 'owner', pg_catalog.now())
  ON CONFLICT (scope) DO UPDATE SET open_max = EXCLUDED.open_max, per_hour = EXCLUDED.per_hour,
                                    updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at;
END
$$;

-- a kill switch (global, main, the tenant) or a live oversight hold (on main, on the tenant, on the parent task) stops every creation by
-- main. The same scope as the API's check (store.main_creation_gate: hq.preflight('main', tenant, parent), kill switch and hold reasons
-- only). Internal: executable by the trigger (definer) only, never by the runtime role (it would be an oracle on other tenants' holds).
CREATE FUNCTION hq.main_creation_held(p_tenant text, p_parent uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT EXISTS (SELECT 1 FROM hq.kill_switch k WHERE k.active AND k.scope IN ('*', 'agent:main', 'tenant:' || p_tenant))
      OR EXISTS (SELECT 1 FROM hq.oversight_holds h
                  WHERE h.lifted_at IS NULL AND h.expires_at > pg_catalog.now()
                    AND ((h.scope_kind = 'agent' AND h.agent_id = 'main') OR (h.scope_kind = 'tenant' AND h.tenant_id = p_tenant)
                         OR (h.scope_kind = 'task' AND h.tenant_id = p_tenant AND h.task_id = p_parent)))
$$;

-- every INSERT into hq.tasks by an owner / agent principal:
--   * READ COMMITTED only (round-5 review C1): the counts and checks below are read after main's advisory lock; under REPEATABLE READ /
--     SERIALIZABLE they would read the snapshot taken before the lock (stale counters, kill switches, parent states);
--   * `created_by` must be the inserting principal ('owner' / 'agent:<id>'): no forged creator escapes the counters below;
--   * `created_at` / `updated_at` are the database's clock at the insert (clock_timestamp(): a backdated row, or the start time of a long
--     transaction, would escape the hourly counters);
--   * the parent (and the origin task of a cross-tenant proposal) is locked FOR SHARE (a concurrent cancel waits, or is seen) and must
--     not be `proposed` (everyone); a TERMINAL (done / failed / cancelled) parent is refused for main's `work` only (owners' follow-ups
--     and overseers' evidence / remediation requests under a finished task stay allowed). The origin task of a cross-tenant proposal must
--     also be readable by the caller and exist: every failure there is the same refusal (no oracle on another tenant);
--   * `origin` is computed (never taken from input): for main, EVERY task is main-rooted (`main_top_level` without a parent,
--     `main_top_level_tree` under one) unless it is an owner-gated cross-tenant proposal or its parent is a LIVE task the OWNER created
--     outside a main-rooted tree; for everybody else it is inherited from a main-rooted parent;
--   * for main: the global hourly counter and the hold / kill switch check for every task; write access, the open cap and the per-tenant
--     hourly cap for a main-rooted one.
-- Every UPDATE: `origin` is immutable (binds every role, the table owner included). An exact replay of an existing key is never refused.
CREATE FUNCTION hq.tasks_main_creation_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_principal text := nullif(pg_catalog.current_setting('hq.principal', true), '');
  v_main      boolean := coalesce(hq.is_gateway_agent() AND hq.current_agent() = 'main' AND hq.current_gateway() = 'TD-A', false);
  v_pstate    text;
  v_pcreator  text;
  v_porig     text;
  v_ostate    text;
  v_limit     integer;
  v_open      integer;
  v_hour      integer;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF NEW.origin IS DISTINCT FROM OLD.origin THEN
      RAISE EXCEPTION 'the origin of a task is immutable' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
  END IF;
  IF v_principal IS NOT NULL THEN
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
      RAISE EXCEPTION 'task creation requires READ COMMITTED' USING ERRCODE = 'invalid_transaction_state';
    END IF;
    IF NEW.created_by IS DISTINCT FROM (CASE WHEN v_principal = 'owner' THEN 'owner'
                                             WHEN v_principal = 'agent' THEN 'agent:' || hq.current_agent() END) THEN
      RAISE EXCEPTION 'created_by must be the inserting principal' USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.created_at := pg_catalog.clock_timestamp();
    NEW.updated_at := NEW.created_at;
  END IF;
  IF v_main THEN
    -- the same lock as store.main_creation_gate: main's creations are counted one at a time
    PERFORM pg_catalog.pg_advisory_xact_lock(726202423);
  END IF;
  IF EXISTS (SELECT 1 FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.idempotency_key = NEW.idempotency_key) THEN
    RETURN NEW;                  -- a replay: the unique key answers it (ON CONFLICT returns the existing task), never counted or refused
  END IF;
  IF NEW.parent_task_id IS NOT NULL THEN
    SELECT t.state, t.created_by, t.origin INTO v_pstate, v_pcreator, v_porig
      FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.task_id = NEW.parent_task_id FOR SHARE;
    IF v_pstate = 'proposed' OR (v_main AND NEW.kind = 'work' AND v_pstate IN ('done', 'failed', 'cancelled')) THEN
      RAISE EXCEPTION 'parent task not live' USING ERRCODE = 'HQ409';
    END IF;
  END IF;
  IF NEW.origin_task_id IS NOT NULL AND NEW.origin_tenant_id IS DISTINCT FROM NEW.tenant_id THEN   -- (the same tenant: the CHECK refuses)
    IF v_principal IS NOT NULL AND NOT hq.agent_can_access(NEW.origin_tenant_id, 'read') THEN
      RAISE EXCEPTION 'parent task not live' USING ERRCODE = 'HQ409';
    END IF;
    SELECT t.state INTO v_ostate FROM hq.tasks t WHERE t.tenant_id = NEW.origin_tenant_id AND t.task_id = NEW.origin_task_id FOR SHARE;
    IF NOT FOUND OR v_ostate = 'proposed' OR (v_main AND NEW.kind = 'work' AND v_ostate IN ('done', 'failed', 'cancelled')) THEN
      RAISE EXCEPTION 'parent task not live' USING ERRCODE = 'HQ409';
    END IF;
  END IF;
  IF v_main THEN
    NEW.origin := CASE WHEN NEW.parent_task_id IS NULL THEN (CASE WHEN NEW.owner_gate IS NULL THEN 'main_top_level' END)
                       WHEN v_pcreator = 'owner' AND v_porig IS NULL AND v_pstate NOT IN ('done', 'failed', 'cancelled') THEN NULL
                       ELSE 'main_top_level_tree' END;
  ELSE
    NEW.origin := CASE WHEN v_porig IS NOT NULL THEN 'main_top_level_tree' END;
    RETURN NEW;
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'main_task_creations_per_hour'), 20);
  IF (SELECT pg_catalog.count(*) FROM hq.tasks t WHERE t.created_by = 'agent:main'
         AND t.created_at > pg_catalog.clock_timestamp() - interval '1 hour') >= v_limit THEN
    RAISE EXCEPTION 'main task creation rate limit' USING ERRCODE = 'HQ429';
  END IF;
  IF hq.main_creation_held(NEW.tenant_id, NEW.parent_task_id) THEN
    RAISE EXCEPTION 'creation by main held' USING ERRCODE = 'HQ423';
  END IF;
  IF NEW.origin IS NULL THEN
    RETURN NEW;
  END IF;
  IF NOT hq.agent_can_access(NEW.tenant_id, 'write') THEN
    RAISE EXCEPTION 'a top-level task needs write access to the tenant' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT c.open_max, c.per_hour INTO v_open, v_hour FROM hq.top_level_caps_of(NEW.tenant_id) c;
  IF (SELECT pg_catalog.count(*) FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.created_by = 'agent:main'
         AND t.origin IS NOT NULL AND t.state NOT IN ('done', 'failed', 'cancelled')) >= v_open THEN
    RAISE EXCEPTION 'open top-level cap' USING ERRCODE = 'HQ409';
  END IF;
  -- every main-rooted task created in the last hour counts, whatever its state now (cancelling frees the open cap, never this one)
  IF (SELECT pg_catalog.count(*) FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.created_by = 'agent:main'
         AND t.origin IS NOT NULL AND t.created_at > pg_catalog.clock_timestamp() - interval '1 hour') >= v_hour THEN
    RAISE EXCEPTION 'top-level rate limit' USING ERRCODE = 'HQ429';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER tasks_main_creation_guard BEFORE INSERT OR UPDATE ON hq.tasks FOR EACH ROW EXECUTE FUNCTION hq.tasks_main_creation_guard();

-- the owner's digest entry for EVERY task main creates, whatever the route (API or raw SQL), one audit event per inserted row
-- (notify_owner): `task.main_top_level` for a main-rooted task, `task.main_created` for the others (a cross-tenant proposal, work under a
-- live owner-created task), with `rooted` and the tenant's main-rooted counts against its caps. Nothing about other tenants: the event
-- sits in this tenant's audit trail, which an overseer of this tenant alone may read (main's global count is in the owner-only caps list).
-- A replay inserts nothing and writes nothing. `via` is informational only: the API sets hq.create_via ('tasks' / 'delegate')
-- for its own inserts, any other insert says 'sql', and a raw-SQL caller can set the setting itself (it proves nothing).
CREATE FUNCTION hq.tasks_main_creation_digest() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_caps  record;
  v_open  bigint;
  v_hour  bigint;
  v_limit integer := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'main_task_creations_per_hour'), 20);
  v_via   text := pg_catalog.current_setting('hq.create_via', true);
BEGIN
  IF NEW.created_by <> 'agent:main' THEN
    RETURN NULL;
  END IF;
  SELECT c.open_max, c.per_hour INTO v_caps FROM hq.top_level_caps_of(NEW.tenant_id) c;
  SELECT pg_catalog.count(*) FILTER (WHERE t.state NOT IN ('done', 'failed', 'cancelled')),
         pg_catalog.count(*) FILTER (WHERE t.created_at > pg_catalog.clock_timestamp() - interval '1 hour')
    INTO v_open, v_hour
    FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.created_by = 'agent:main' AND t.origin IS NOT NULL;
  PERFORM hq.audit_append('agent:main', 'TD-A', 'main', NEW.tenant_id, NEW.task_id,
                          CASE WHEN NEW.origin IS NOT NULL THEN 'task.main_top_level' ELSE 'task.main_created' END, NULL, NULL, 'created', NULL,
                          pg_catalog.jsonb_build_object('origin', NEW.origin, 'rooted', NEW.origin IS NOT NULL, 'parent', NEW.parent_task_id,
                                                        'owner_gate', NEW.owner_gate, 'assignee', NEW.assignee, 'kind', NEW.kind,
                                                        'via', CASE WHEN v_via IN ('tasks', 'delegate') THEN v_via ELSE 'sql' END,
                                                        'open', v_open, 'open_max', v_caps.open_max, 'last_hour', v_hour,
                                                        'per_hour', v_caps.per_hour, 'main_per_hour', v_limit,
                                                        'notify_owner', true));
  RETURN NULL;
END
$$;
CREATE TRIGGER tasks_main_creation_digest AFTER INSERT ON hq.tasks FOR EACH ROW EXECUTE FUNCTION hq.tasks_main_creation_digest();

-- what blocks a wake-up in the task's ANCESTOR chain: 'proposed' (an ancestor still waits for the owner: since this migration no task can
-- be created under a proposed parent, so this is belt and braces), 'terminal' (an ancestor is done / failed / cancelled: the dispatcher
-- blocks the dispatch of MAIN's work there for good instead of waking it), else 'live'. Answers the owner and the dispatcher only (NULL otherwise).
CREATE FUNCTION hq.task_chain_blocker(p_tenant text, p_task uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT CASE WHEN hq.is_owner() OR hq.is_dispatcher() THEN (
    WITH RECURSIVE up(task_id, parent_task_id, state, depth) AS (
      SELECT t.task_id, t.parent_task_id, t.state, 1 FROM hq.tasks t
       WHERE t.tenant_id = p_tenant AND t.task_id = (SELECT x.parent_task_id FROM hq.tasks x WHERE x.tenant_id = p_tenant AND x.task_id = p_task)
      UNION ALL
      SELECT t.task_id, t.parent_task_id, t.state, u.depth + 1 FROM hq.tasks t JOIN up u ON t.task_id = u.parent_task_id
       WHERE t.tenant_id = p_tenant AND u.depth < 8)
    SELECT CASE WHEN bool_or(up.state = 'proposed') THEN 'proposed'
                WHEN bool_or(up.state IN ('done', 'failed', 'cancelled')) THEN 'terminal' ELSE 'live' END FROM up) END
$$;

-- 0010's dispatch insert policy, narrowed (third review): main requests a wake-up only for a task MAIN created (a delegation's own
-- task); a dispatch row on the owner's (or anyone else's) task is the owner's to make. The owner's path is unchanged.
DROP POLICY task_dispatches_insert ON hq.task_dispatches;
CREATE POLICY task_dispatches_insert ON hq.task_dispatches FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND (hq.is_owner() OR (hq.current_agent() = 'main' AND hq.current_gateway() = 'TD-A'
              AND requested_by = 'agent:main' AND hq.agent_can_access(tenant_id, 'draft')
              AND EXISTS (SELECT 1 FROM hq.tasks t WHERE t.tenant_id = task_dispatches.tenant_id AND t.task_id = task_dispatches.task_id
                             AND t.created_by = 'agent:main'))));

-- ══ (2) explicit shares of notes and artifacts ═══════════════════════════════════════════════════════════════════════════
ALTER TABLE hq.notes ADD COLUMN share_task_id uuid;
ALTER TABLE hq.notes ADD CONSTRAINT notes_share_task_fk FOREIGN KEY (tenant_id, share_task_id) REFERENCES hq.tasks(tenant_id, task_id);
ALTER TABLE hq.artifacts ADD COLUMN share_task_id uuid;
ALTER TABLE hq.artifacts ADD CONSTRAINT artifacts_share_task_fk FOREIGN KEY (tenant_id, share_task_id) REFERENCES hq.tasks(tenant_id, task_id);

-- a valid share target for a row written in p_task: p_task itself or one of its ancestors (hq.task_chain: same tenant, readable), whose
-- assignee (if any) is in the CALLER's trust domain
CREATE FUNCTION hq.share_target_valid(p_tenant text, p_task uuid, p_share uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT p_share IS NOT NULL AND hq.current_gateway() IS NOT NULL
     AND p_share = ANY (hq.task_chain(p_tenant, p_task))
     AND NOT EXISTS (SELECT 1 FROM hq.tasks t JOIN hq.agents a ON a.agent_id = t.assignee
                      WHERE t.tenant_id = p_tenant AND t.task_id = p_share AND a.trust_domain IS DISTINCT FROM hq.current_gateway())
$$;

-- 0013's rule (a live binding to a task related to the row's task) OR an explicit share: the live bound task is in the subtree of the
-- share target (the target is in its ancestor chain) and the target is in the chain of the row's task (re-asserted, not trusted)
CREATE FUNCTION hq.task_scope_visible(p_tenant text, p_task uuid, p_share uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT hq.is_gateway_agent() AND EXISTS (
    SELECT 1 FROM hq.session_bindings b JOIN hq.tasks t ON t.tenant_id = b.tenant_id AND t.task_id = b.task_id
     WHERE b.agent_id = hq.current_agent() AND b.gateway = hq.current_gateway() AND b.tenant_id = p_tenant
       AND b.superseded_at IS NULL AND b.revoked_at IS NULL AND b.expires_at > pg_catalog.now()
       AND t.state NOT IN ('proposed', 'done', 'failed', 'cancelled') AND t.assignee = b.agent_id
       AND hq.agent_can_access(b.tenant_id, 'read')
       AND (hq.task_related(p_tenant, b.task_id, p_task)
            OR (p_share IS NOT NULL AND p_share = ANY (hq.task_chain(p_tenant, b.task_id))
                AND p_share = ANY (hq.task_chain(p_tenant, p_task)))))
$$;

DROP POLICY artifacts_read ON hq.artifacts;
CREATE POLICY artifacts_read ON hq.artifacts FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_gateway_agent() AND gateway = hq.current_gateway() AND hq.task_scope_visible(tenant_id, task_id, share_task_id)));
DROP POLICY notes_read ON hq.notes;
CREATE POLICY notes_read ON hq.notes FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.is_gateway_agent() AND gateway = hq.current_gateway() AND hq.task_scope_visible(tenant_id, task_id, share_task_id)));

-- 0013's hq.artifact_put with the share target: validated (HQ404 'share task not found' for anything that is not the writer's own
-- chain in its trust domain), part of the idempotency comparison, stored on the row and in the audit event
CREATE FUNCTION hq.artifact_put(p_tenant text, p_task uuid, p_filename text, p_media text, p_content text, p_sha text, p_key text,
                                p_share uuid)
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
  PERFORM pg_catalog.pg_advisory_xact_lock(726202415, pg_catalog.hashtext(v_agent));
  PERFORM pg_catalog.pg_advisory_xact_lock(726202420, pg_catalog.hashtext(p_tenant || '|' || p_task::text));
  PERFORM pg_catalog.pg_advisory_xact_lock(726202416, pg_catalog.hashtext(p_tenant || '|' || p_task::text || '|' || p_filename));
  IF NOT hq.lock_live_binding(p_tenant, p_task)
     OR NOT hq.agent_can_access(p_tenant, CASE WHEN v_gw = 'TD-A' THEN 'draft' ELSE 'read' END) THEN
    RAISE EXCEPTION 'no live session binding for the task' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_share IS NOT NULL AND NOT hq.share_target_valid(p_tenant, p_task, p_share) THEN
    RAISE EXCEPTION 'share task not found' USING ERRCODE = 'HQ404';
  END IF;
  SELECT * INTO v_row FROM hq.artifacts a WHERE a.tenant_id = p_tenant AND a.task_id = p_task AND a.agent_id = v_agent AND a.idempotency_key = p_key;
  IF FOUND THEN
    IF v_row.filename <> p_filename OR v_row.sha256 <> p_sha OR v_row.media_type <> p_media OR v_row.share_task_id IS DISTINCT FROM p_share THEN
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
  INSERT INTO hq.artifacts (tenant_id, task_id, filename, version, media_type, size_bytes, sha256, content, agent_id, gateway, idempotency_key,
                            share_task_id)
  VALUES (p_tenant, p_task, p_filename, v_ver, p_media, v_size, p_sha, p_content, v_agent, v_gw, p_key, p_share)
  RETURNING artifacts.artifact_id INTO v_id;
  PERFORM hq.audit_append('agent:' || v_agent, v_gw, v_agent, p_tenant, p_task, 'artifact.put', 'internal-write', p_sha, 'ok', NULL,
                          pg_catalog.jsonb_build_object('artifact', v_id, 'filename', p_filename, 'version', v_ver, 'bytes', v_size, 'media_type', p_media,
                                                        'share_task', p_share));
  RETURN QUERY SELECT v_id, v_ver, true;
END
$$;

-- 0013's hq.note_put with the share target (same rules as artifact_put above)
CREATE FUNCTION hq.note_put(p_tenant text, p_task uuid, p_title text, p_content text, p_sha text, p_key text, p_share uuid)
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
  PERFORM pg_catalog.pg_advisory_xact_lock(726202419, pg_catalog.hashtext(p_tenant || '|' || v_gw));
  IF NOT hq.lock_live_binding(p_tenant, p_task)
     OR NOT hq.agent_can_access(p_tenant, CASE WHEN v_gw = 'TD-A' THEN 'draft' ELSE 'read' END) THEN
    RAISE EXCEPTION 'no live session binding for the task' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_share IS NOT NULL AND NOT hq.share_target_valid(p_tenant, p_task, p_share) THEN
    RAISE EXCEPTION 'share task not found' USING ERRCODE = 'HQ404';
  END IF;
  SELECT * INTO v_row FROM hq.notes n WHERE n.tenant_id = p_tenant AND n.agent_id = v_agent AND n.idempotency_key = p_key;
  IF FOUND THEN
    IF v_row.sha256 <> p_sha OR v_row.title <> p_title OR v_row.task_id <> p_task OR v_row.share_task_id IS DISTINCT FROM p_share THEN
      RAISE EXCEPTION 'idempotency key reused with a different request' USING ERRCODE = 'HQ409';
    END IF;
    RETURN QUERY SELECT v_row.note_id, false;
    RETURN;
  END IF;
  v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'note_puts_per_agent_per_hour'), 60);
  IF (SELECT pg_catalog.count(*) FROM hq.notes n WHERE n.agent_id = v_agent AND n.created_at > pg_catalog.now() - interval '1 hour') >= v_limit THEN
    RAISE EXCEPTION 'note rate limit' USING ERRCODE = 'HQ429';
  END IF;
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
  INSERT INTO hq.notes (tenant_id, task_id, agent_id, gateway, title, content, size_bytes, sha256, idempotency_key, share_task_id)
  VALUES (p_tenant, p_task, v_agent, v_gw, p_title, p_content, v_size, p_sha, p_key, p_share)
  RETURNING notes.note_id INTO v_id;
  PERFORM hq.audit_append('agent:' || v_agent, v_gw, v_agent, p_tenant, p_task, 'note.put', 'internal-write', p_sha, 'ok', NULL,
                          pg_catalog.jsonb_build_object('note', v_id, 'bytes', v_size, 'gateway', v_gw, 'share_task', p_share));
  RETURN QUERY SELECT v_id, true;
END
$$;

-- ── privileges ───────────────────────────────────────────────────────────────────────────────────────────────────────────
-- the 0013 signatures (no share target) stay, but only the new ones are executable by the runtime role
REVOKE EXECUTE ON FUNCTION hq.artifact_put(text, uuid, text, text, text, text, text), hq.note_put(text, uuid, text, text, text, text)
  FROM safwan_app;
REVOKE ALL ON FUNCTION hq.top_level_caps_of(text), hq.set_top_level_caps(text, integer, integer), hq.main_creation_held(text, uuid),
  hq.tasks_main_creation_guard(), hq.tasks_main_creation_digest(), hq.task_chain_blocker(text, uuid), hq.share_target_valid(text, uuid, uuid), hq.task_scope_visible(text, uuid, uuid),
  hq.artifact_put(text, uuid, text, text, text, text, text, uuid), hq.note_put(text, uuid, text, text, text, text, uuid) FROM PUBLIC;
-- hq.main_creation_held and the two trigger functions are internal (reached only through the triggers): no EXECUTE for the runtime role
GRANT EXECUTE ON FUNCTION hq.top_level_caps_of(text), hq.set_top_level_caps(text, integer, integer), hq.task_chain_blocker(text, uuid),
  hq.share_target_valid(text, uuid, uuid), hq.task_scope_visible(text, uuid, uuid),
  hq.artifact_put(text, uuid, text, text, text, text, text, uuid), hq.note_put(text, uuid, text, text, text, text, uuid) TO safwan_app;
