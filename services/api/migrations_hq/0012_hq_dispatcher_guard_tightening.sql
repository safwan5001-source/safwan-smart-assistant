-- HQ track 0012 (Phase 4, second independent review, finding 7): the dispatcher may no longer forge an outcome on a pending dispatch.
-- After 0011 a compromised dispatcher key could (a) mark a pending dispatch `woken` with an arbitrary session key although no hook was
-- sent and no binding exists, and (b) cancel a pending audit dispatch, silently suppressing the audit. Now, for any non-owner writer:
--   * `woken` requires the DETERMINISTIC session key the dispatcher derives for that task AND a live binding the dispatcher itself made
--     for that agent / task / key (bind_session already requires a pending dispatch);
--   * `cancelled` requires that the task is really no longer dispatchable (not assigned / in progress, or reassigned away from the agent).
-- The owner keeps full control. Replaces the function only (the trigger from 0011 already calls it).
CREATE OR REPLACE FUNCTION hq.task_dispatches_update_guard() RETURNS trigger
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
  IF NEW.status = 'woken' THEN
    IF NEW.session_key IS DISTINCT FROM ('hook:hq:' || left(replace(NEW.task_id::text, '-', ''), 20)) THEN
      RAISE EXCEPTION 'the wake-up must use the deterministic session key of the task' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM hq.session_bindings b
                    WHERE b.tenant_id = NEW.tenant_id AND b.task_id = NEW.task_id AND b.agent_id = NEW.agent_id
                      AND b.session_key = NEW.session_key AND b.bound_by = 'dispatcher'
                      AND b.revoked_at IS NULL AND b.superseded_at IS NULL AND b.expires_at > now()) THEN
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
