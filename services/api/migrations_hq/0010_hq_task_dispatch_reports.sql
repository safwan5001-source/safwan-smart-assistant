-- HQ track 0010 (Phase 3, organisational operation): delegation briefs, the control plane's wake-up dispatcher, task reports.
-- Additive, HQ track only. Until now the design said "the CP wakes the agent through the gateway's /hooks on a bound hook:hq:
-- session" but nothing did it, and specialists had no way to hand results back. This closes that loop without giving BASHT any
-- power to wake an agent directly (every wake-up passes the control plane's gates):
--   * hq.task_dispatches  one row per delegated task: the brief BASHT (or the owner) wrote, and the dispatcher's state
--                         pending -> woken | blocked (hold / kill switch / quota / readiness) | failed (gateway refused / unreachable).
--                         Only the OWNER principal (the BASHT app / its scheduled dispatcher) binds and wakes (hq.bind_session is
--                         owner-only since 0002). Overseers' (TD-B) work is never delegated by BASHT.
--   * hq.task_reports     the assignee's result for its task (summary + artifact references), from its BOUND session only;
--                         append-only; BASHT (coordinator) and the owner read them to review and close the task.
CREATE TABLE hq.task_dispatches (
  tenant_id    text NOT NULL,
  task_id      uuid NOT NULL,
  agent_id     text NOT NULL REFERENCES hq.agents(agent_id),
  brief        text NOT NULL CHECK (length(btrim(brief)) BETWEEN 1 AND 4000),
  requested_by text NOT NULL CHECK (requested_by ~ '^(owner|agent:main)$'),
  status       text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'woken', 'blocked', 'failed', 'cancelled')),
  reason       text CHECK (reason IS NULL OR length(reason) <= 300),
  session_key  text CHECK (session_key IS NULL OR session_key ~ '^hook:hq:[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
  attempts     integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 20),
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, task_id),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (agent_id NOT IN ('main', 'miyar', 'haseen') OR requested_by = 'owner'),     -- BASHT never wakes an overseer (or itself)
  CHECK (status <> 'woken' OR session_key IS NOT NULL)
);
CREATE INDEX task_dispatches_pending ON hq.task_dispatches (status, updated_at);

CREATE TABLE hq.task_reports (
  report_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id   text NOT NULL,
  task_id     uuid NOT NULL,
  agent_id    text NOT NULL REFERENCES hq.agents(agent_id),
  summary     text NOT NULL CHECK (length(btrim(summary)) BETWEEN 1 AND 8000),
  artifacts   jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(artifacts) = 'array' AND jsonb_array_length(artifacts) <= 20
                                                       AND pg_column_size(artifacts) <= 8192),
  outcome     text NOT NULL CHECK (outcome IN ('completed', 'partial', 'blocked', 'needs_owner')),
  created_at  timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id)
);
CREATE INDEX task_reports_by_task ON hq.task_reports (tenant_id, task_id, report_id);
CREATE TRIGGER task_reports_append_only BEFORE UPDATE OR DELETE ON hq.task_reports FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER task_reports_no_truncate BEFORE TRUNCATE ON hq.task_reports FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

ALTER TABLE hq.task_dispatches ENABLE ROW LEVEL SECURITY;
CREATE POLICY task_dispatches_read ON hq.task_dispatches FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (hq.current_agent() = 'main' AND hq.current_gateway() = 'TD-A' AND hq.agent_can_access(tenant_id, 'read'))
         OR agent_id = hq.current_agent());
CREATE POLICY task_dispatches_insert ON hq.task_dispatches FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND (hq.is_owner() OR (hq.current_agent() = 'main' AND hq.current_gateway() = 'TD-A'
              AND requested_by = 'agent:main' AND hq.agent_can_access(tenant_id, 'draft'))));
CREATE POLICY task_dispatches_owner_update ON hq.task_dispatches FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.task_reports ENABLE ROW LEVEL SECURITY;
CREATE POLICY task_reports_read ON hq.task_reports FOR SELECT TO safwan_app
  USING (hq.is_owner() OR agent_id = hq.current_agent()
         OR (hq.current_agent() = 'main' AND hq.current_gateway() = 'TD-A' AND hq.agent_can_access(tenant_id, 'read')));
CREATE POLICY task_reports_insert ON hq.task_reports FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'read'));

GRANT SELECT, INSERT ON hq.task_dispatches TO safwan_app;
GRANT UPDATE (status, reason, session_key, attempts, updated_at) ON hq.task_dispatches TO safwan_app;
GRANT SELECT, INSERT ON hq.task_reports TO safwan_app;
