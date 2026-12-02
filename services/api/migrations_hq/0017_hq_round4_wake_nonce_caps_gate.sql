-- HQ track 0017 (CP tools, round 4: independent security review of the round-3 owner decisions).
--   (D) No capability on stored-but-unenforced caps, at the DATABASE: an hq.grants row may not name an operation that overlaps a row of
--       the grant vocabulary (hq.grantable_operations) whose caps no executor enforces (caps_enforced = false). This closes POST /grants
--       (owner AND main) as a way around the vocabulary gate: operations that carry caps are not grantable at all until enforced.
--       Operations outside the vocabulary (plain tool allowances) are unaffected. (Owner decision 12 of CP_TOOLS_DESIGN.md is reversed.)
--   (A) The dispatcher's session key is no longer derivable from the task id: every dispatch row carries a random `wake_nonce`, the
--       dispatcher binds `hook:hq:<first 20 hex of the task id>-<32 hex nonce>` and nothing else (trigger on hq.session_bindings), and the
--       `woken` guard requires exactly that key. The nonce and the woken session key are not readable by the runtime role (column
--       privileges); the dispatcher obtains the key through hq.dispatch_session_key() only.
--   (C) The dispatcher never binds a task that is still `proposed` (owner-gated cross-tenant delegations and every other proposal).
--   (C) main's task-creation limit: the 0016 limit row is renamed: it now counts EVERY task main creates or delegates (app/hq/store.py).
-- 0013 / 0014 were revised in place in the same round (this branch is unmerged: databases that applied the earlier 0013 / 0014 must be reset).
--
-- ROLLBACK-BEGIN  (manual forward-fix aid, owner role; `python -m app.hq.migrate rollback --confirm-drop-hq` drops the WHOLE track)
--   DROP TRIGGER IF EXISTS grants_caps_gate ON hq.grants;
--   DROP FUNCTION IF EXISTS hq.grants_caps_gate();
--   DROP FUNCTION IF EXISTS hq.operation_caps_unenforced(text);
--   DROP TRIGGER IF EXISTS session_bindings_dispatcher_guard ON hq.session_bindings;
--   DROP FUNCTION IF EXISTS hq.session_bindings_dispatcher_guard();
--   CREATE OR REPLACE FUNCTION hq.task_dispatches_update_guard() RETURNS trigger
--   LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
--   AS $$
--   BEGIN
--     IF hq.is_owner() THEN RETURN NEW; END IF;
--     IF OLD.status <> 'pending' THEN
--       RAISE EXCEPTION 'only a pending dispatch can change' USING ERRCODE = 'insufficient_privilege';
--     END IF;
--     IF NEW.attempts < OLD.attempts THEN
--       RAISE EXCEPTION 'dispatch attempts never decrease' USING ERRCODE = 'insufficient_privilege';
--     END IF;
--     IF NEW.session_key IS DISTINCT FROM OLD.session_key AND NEW.status <> 'woken' THEN
--       RAISE EXCEPTION 'a session key is recorded only with the wake-up' USING ERRCODE = 'insufficient_privilege';
--     END IF;
--     IF NEW.status = 'woken' THEN
--       IF NEW.session_key IS DISTINCT FROM ('hook:hq:' || left(replace(NEW.task_id::text, '-', ''), 20)) THEN
--         RAISE EXCEPTION 'the wake-up must use the deterministic session key of the task' USING ERRCODE = 'insufficient_privilege';
--       END IF;
--       IF NOT EXISTS (SELECT 1 FROM hq.session_bindings b
--                       WHERE b.tenant_id = NEW.tenant_id AND b.task_id = NEW.task_id AND b.agent_id = NEW.agent_id
--                         AND b.session_key = NEW.session_key AND b.bound_by = 'dispatcher'
--                         AND b.revoked_at IS NULL AND b.superseded_at IS NULL AND b.expires_at > now()) THEN
--         RAISE EXCEPTION 'a dispatch is marked woken only after the dispatcher bound that session' USING ERRCODE = 'insufficient_privilege';
--       END IF;
--     END IF;
--     IF NEW.status = 'cancelled' THEN
--       IF EXISTS (SELECT 1 FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.task_id = NEW.task_id
--                   AND t.state IN ('assigned', 'in_progress') AND t.assignee = NEW.agent_id) THEN
--         RAISE EXCEPTION 'a dispatch is cancelled only when its task is no longer assigned to the agent' USING ERRCODE = 'insufficient_privilege';
--       END IF;
--     END IF;
--     RETURN NEW;
--   END
--   $$;
--   DROP FUNCTION IF EXISTS hq.dispatch_session_key(text, uuid);
--   DROP FUNCTION IF EXISTS hq.dispatch_key_of(uuid, text);
--   GRANT SELECT ON hq.task_dispatches TO safwan_app;
--   ALTER TABLE hq.task_dispatches DROP COLUMN IF EXISTS wake_nonce;
--   UPDATE hq.limits SET name = 'delegations_without_parent_per_main_per_hour' WHERE name = 'main_task_creations_per_hour';
--   DELETE FROM hq.schema_migrations WHERE version = '0017';
-- ROLLBACK-END

-- ── (A) an unguessable dispatcher session key ────────────────────────────────────────────────────────────────────────────
-- 32 hex = the 122 random bits of a v4 uuid (gen_random_uuid, pg_strong_random). Volatile default: every existing row gets its own.
ALTER TABLE hq.task_dispatches ADD COLUMN wake_nonce text NOT NULL DEFAULT pg_catalog.replace(gen_random_uuid()::text, '-', '')
  CHECK (wake_nonce ~ '^[0-9a-f]{32}$');

-- the ONE session key the dispatcher may bind / record for a dispatch (logical form; the gateway may store it as agent:<id>:hook:hq:...)
CREATE FUNCTION hq.dispatch_key_of(p_task uuid, p_nonce text) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp
AS $$ SELECT 'hook:hq:' || pg_catalog.left(pg_catalog.replace(p_task::text, '-', ''), 20) || '-' || p_nonce $$;

-- the dispatcher (or the owner) asks for the key of a dispatch; nobody else learns the nonce
CREATE FUNCTION hq.dispatch_session_key(p_tenant text, p_task uuid) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE v_nonce text;
BEGIN
  IF NOT (hq.is_dispatcher() OR hq.is_owner()) THEN
    RAISE EXCEPTION 'only the dispatcher reads a dispatch session key' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT d.wake_nonce INTO v_nonce FROM hq.task_dispatches d WHERE d.tenant_id = p_tenant AND d.task_id = p_task;
  IF v_nonce IS NULL THEN
    RETURN NULL;
  END IF;
  RETURN hq.dispatch_key_of(p_task, v_nonce);
END
$$;

-- the nonce and the recorded wake-up key are not readable by the runtime role (main and the assignee read their dispatch rows through
-- RLS): column privileges, every other column stays readable. Columns added later must be granted here explicitly.
REVOKE SELECT ON hq.task_dispatches FROM safwan_app;
GRANT SELECT (tenant_id, task_id, agent_id, brief, requested_by, status, reason, attempts, created_at, updated_at, kind)
  ON hq.task_dispatches TO safwan_app;

-- (A) + (C) a binding made by the dispatcher: only for a PENDING dispatch of exactly this agent / task, only with the dispatch's own
-- key, and never for a task that is still `proposed` (an owner-gated cross-tenant delegation waits for the owner). Owner binds unchanged.
CREATE FUNCTION hq.session_bindings_dispatcher_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.bound_by !~ '^owner' THEN
    IF NOT EXISTS (SELECT 1 FROM hq.task_dispatches d
                    WHERE d.tenant_id = NEW.tenant_id AND d.task_id = NEW.task_id AND d.agent_id = NEW.agent_id AND d.status = 'pending'
                      AND NEW.session_key = hq.dispatch_key_of(d.task_id, d.wake_nonce)) THEN
      RAISE EXCEPTION 'the dispatcher binds only the session key of a pending dispatch' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF EXISTS (SELECT 1 FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.task_id = NEW.task_id AND t.state = 'proposed') THEN
      RAISE EXCEPTION 'a proposed task is not bound before the owner accepts it' USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER session_bindings_dispatcher_guard BEFORE INSERT ON hq.session_bindings
  FOR EACH ROW EXECUTE FUNCTION hq.session_bindings_dispatcher_guard();

-- replaces 0012's version: `woken` requires the dispatch's own (nonce) key instead of the derivable one; the nonce never changes
CREATE OR REPLACE FUNCTION hq.task_dispatches_update_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.wake_nonce IS DISTINCT FROM OLD.wake_nonce THEN
    RAISE EXCEPTION 'the wake nonce of a dispatch is immutable' USING ERRCODE = 'insufficient_privilege';
  END IF;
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
  IF NEW.status = 'woken' THEN
    IF NEW.session_key IS DISTINCT FROM hq.dispatch_key_of(NEW.task_id, NEW.wake_nonce) THEN
      RAISE EXCEPTION 'the wake-up must use the session key of the dispatch' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM hq.session_bindings b
                    WHERE b.tenant_id = NEW.tenant_id AND b.task_id = NEW.task_id AND b.agent_id = NEW.agent_id
                      AND b.session_key = NEW.session_key AND b.bound_by = 'dispatcher'
                      AND b.revoked_at IS NULL AND b.superseded_at IS NULL AND b.expires_at > pg_catalog.now()) THEN
      RAISE EXCEPTION 'a dispatch is marked woken only after the dispatcher bound that session' USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  IF NEW.status = 'cancelled' THEN
    IF EXISTS (SELECT 1 FROM hq.tasks t WHERE t.tenant_id = NEW.tenant_id AND t.task_id = NEW.task_id
                AND t.state IN ('assigned', 'in_progress') AND t.assignee = NEW.agent_id) THEN
      RAISE EXCEPTION 'a dispatch is cancelled only when its task is no longer assigned to the agent' USING ERRCODE = 'insufficient_privilege';
    END IF;
  END IF;
  RETURN NEW;
END
$$;

-- ── (D) no grant row on caps that nothing enforces ────────────────────────────────────────────────────────────────────────
-- true when the grant operation `p_op` (exact, or `prefix*`) OVERLAPS a vocabulary row whose caps are not enforced: an exact name that
-- the row covers, or a wildcard whose prefix reaches into the row (e.g. `broker__*` overlaps `broker__media_*`).
CREATE FUNCTION hq.operation_caps_unenforced(p_op text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  WITH o AS (SELECT pg_catalog.right(p_op, 1) = '*' AS wild,
                    CASE WHEN pg_catalog.right(p_op, 1) = '*' THEN pg_catalog.left(p_op, pg_catalog.length(p_op) - 1) ELSE p_op END AS pre)
  SELECT EXISTS (
    SELECT 1 FROM hq.grantable_operations g, o
     CROSS JOIN LATERAL (SELECT pg_catalog.right(g.pattern, 1) = '*' AS wild,
                                CASE WHEN pg_catalog.right(g.pattern, 1) = '*' THEN pg_catalog.left(g.pattern, pg_catalog.length(g.pattern) - 1)
                                     ELSE g.pattern END AS pre) v
     WHERE NOT g.caps_enforced
       AND CASE
             WHEN NOT o.wild AND NOT v.wild THEN o.pre = v.pre
             WHEN NOT o.wild AND v.wild     THEN pg_catalog.starts_with(o.pre, v.pre)
             WHEN o.wild AND NOT v.wild     THEN pg_catalog.starts_with(v.pre, o.pre)
             ELSE pg_catalog.starts_with(o.pre, v.pre) OR pg_catalog.starts_with(v.pre, o.pre)
           END)
$$;

CREATE FUNCTION hq.grants_caps_gate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE v_op text;
BEGIN
  FOREACH v_op IN ARRAY NEW.operations LOOP
    IF hq.operation_caps_unenforced(v_op) THEN
      RAISE EXCEPTION 'operation caps not enforced: %', v_op USING ERRCODE = 'HQ422';
    END IF;
  END LOOP;
  RETURN NEW;
END
$$;
CREATE TRIGGER grants_caps_gate BEFORE INSERT OR UPDATE OF operations ON hq.grants FOR EACH ROW EXECUTE FUNCTION hq.grants_caps_gate();

-- ── (C) main's task-creation limit: one counter for every task main creates (POST /tasks) or delegates, in any tenant ──────────
UPDATE hq.limits SET name = 'main_task_creations_per_hour' WHERE name = 'delegations_without_parent_per_main_per_hour';
INSERT INTO hq.limits (name, value) VALUES ('main_task_creations_per_hour', 20) ON CONFLICT (name) DO NOTHING;

REVOKE ALL ON FUNCTION hq.dispatch_key_of(uuid, text), hq.dispatch_session_key(text, uuid), hq.session_bindings_dispatcher_guard(),
  hq.operation_caps_unenforced(text), hq.grants_caps_gate() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.dispatch_key_of(uuid, text), hq.dispatch_session_key(text, uuid), hq.operation_caps_unenforced(text)
  TO safwan_app;
