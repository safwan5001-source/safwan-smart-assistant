-- HQ track 0006 (P2 Track C, item 9): the authoritative usage meter and the pre-call budget guard.
-- Additive, HQ track only: 0001..0005 are applied files and are never edited. CREATE OR REPLACE keeps the OID of
-- hq.budget_status (used by hq.preflight) with the same signature. Same hardening as before.
--
--   * hq.model_prices          versioned price table (USD per million tokens; SIMULATION prices seeded, flagged simulation = true).
--                              Rows are never updated: a new version is a new row; the price in force is the newest
--                              effective_from <= now() for (provider, model), else the ('*', '*') conservative default.
--   * hq.model_usage_events    provider-reported usage per model call, posted by the GATEWAY principal (TD-A / TD-B) that made
--                              the call; idempotent by (provider, request_id); the COST IS COMPUTED HERE from the price table
--                              (a client never sends a cost); append-only.
--   * hq.budget_reservations   a pre-call reservation of the ESTIMATED cost (POST /budget/precheck), settled by the actual
--                              event (or released by the gateway when the call never reached the provider). An unsettled
--                              reservation past its expiry is counted as SPENT at its estimate (lapsed): omitting the event
--                              never makes a call free.
--   * hq.budget_settings       one row: the budget time zone (DEC-19: Asia/Riyadh) and the reservation TTL. Periods are calendar
--                              days / months in that zone; every timestamp is stored in UTC (timestamptz).
-- Budgets enforce: owner- or broker-recorded hq.usage_samples (as before; gateway samples stay advisory) + model usage events +
-- lapsed reservations. The pre-call guard additionally counts ACTIVE reservations and the new estimate, under one advisory lock,
-- so concurrent calls can never overshoot a cap (hard deny at 100 % including reservations).

-- ── settings ───────────────────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.budget_settings (
  singleton               boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  timezone                text NOT NULL DEFAULT 'Asia/Riyadh' CHECK (length(timezone) BETWEEN 1 AND 64),
  reservation_ttl_seconds integer NOT NULL DEFAULT 300 CHECK (reservation_ttl_seconds BETWEEN 30 AND 3600),
  updated_by              text NOT NULL,
  updated_at              timestamptz NOT NULL DEFAULT now()
);
INSERT INTO hq.budget_settings (singleton, updated_by) VALUES (true, 'seed');

CREATE FUNCTION hq.budget_settings_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_timezone_names z WHERE z.name = NEW.timezone) THEN
    RAISE EXCEPTION 'unknown time zone' USING ERRCODE = 'check_violation';
  END IF;
  NEW.updated_at := pg_catalog.now();
  RETURN NEW;
END
$$;
CREATE TRIGGER budget_settings_guard BEFORE INSERT OR UPDATE ON hq.budget_settings FOR EACH ROW EXECUTE FUNCTION hq.budget_settings_guard();

-- start of the current day / month in the budget zone, as an absolute instant
CREATE FUNCTION hq.budget_period_start(p_period text) RETURNS timestamptz
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT pg_catalog.date_trunc(p_period, pg_catalog.now() AT TIME ZONE s.timezone) AT TIME ZONE s.timezone
    FROM hq.budget_settings s WHERE s.singleton
$$;

-- ── prices ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.model_prices (
  price_id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  price_version        text NOT NULL CHECK (price_version ~ '^[a-z0-9][a-z0-9_.:-]{1,63}$'),
  provider             text NOT NULL CHECK (provider = '*' OR provider ~ '^[a-z][a-z0-9_.-]{1,31}$'),
  model                text NOT NULL CHECK (model = '*' OR model ~ '^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,99}$'),
  input_per_mtok       numeric(14, 6) NOT NULL CHECK (input_per_mtok >= 0),
  output_per_mtok      numeric(14, 6) NOT NULL CHECK (output_per_mtok >= 0),
  cache_read_per_mtok  numeric(14, 6) NOT NULL CHECK (cache_read_per_mtok >= 0),
  cache_write_per_mtok numeric(14, 6) NOT NULL CHECK (cache_write_per_mtok >= 0),
  simulation           boolean NOT NULL,
  effective_from       timestamptz NOT NULL DEFAULT now(),
  created_by           text NOT NULL,
  created_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (price_version, provider, model),
  CHECK ((provider = '*') = (model = '*'))
);
CREATE INDEX model_prices_lookup ON hq.model_prices (provider, model, effective_from DESC);
-- SIMULATION prices (not provider list prices; the owner adds real ones as a new version). The '*' row is the conservative
-- default for a model without a row: a call of an unknown model is never free.
INSERT INTO hq.model_prices (price_version, provider, model, input_per_mtok, output_per_mtok, cache_read_per_mtok,
                             cache_write_per_mtok, simulation, effective_from, created_by) VALUES
  ('sim-2026-11', '*',         '*',             30, 150, 30, 40, true, '2026-01-01T00:00:00Z', 'seed'),
  ('sim-2026-11', 'anthropic', 'sim-claude-l',  15,  75, 1.5, 18.75, true, '2026-01-01T00:00:00Z', 'seed'),
  ('sim-2026-11', 'anthropic', 'sim-claude-m',   3,  15, 0.3, 3.75, true, '2026-01-01T00:00:00Z', 'seed'),
  ('sim-2026-11', 'openai',    'sim-gpt-l',     10,  40, 2.5, 10, true, '2026-01-01T00:00:00Z', 'seed'),
  ('sim-2026-11', 'openai',    'sim-gpt-s',      1,   2, 0.5, 1, true, '2026-01-01T00:00:00Z', 'seed');

CREATE FUNCTION hq.model_price(p_provider text, p_model text) RETURNS TABLE (price_id bigint, price_version text, is_default boolean,
  input_per_mtok numeric, output_per_mtok numeric, cache_read_per_mtok numeric, cache_write_per_mtok numeric, simulation boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT p.price_id, p.price_version, p.provider = '*', p.input_per_mtok, p.output_per_mtok, p.cache_read_per_mtok,
         p.cache_write_per_mtok, p.simulation
    FROM hq.model_prices p
   WHERE p.effective_from <= pg_catalog.now()
     AND ((p.provider = p_provider AND p.model = p_model) OR p.provider = '*')
   ORDER BY (p.provider = '*'), p.effective_from DESC, p.price_id DESC
   LIMIT 1
$$;

-- ── usage events and reservations ──────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.budget_reservations (
  reservation_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  agent_id            text NOT NULL REFERENCES hq.agents(agent_id),
  gateway             text NOT NULL CHECK (gateway IN ('TD-A', 'TD-B')),
  provider            text NOT NULL CHECK (provider ~ '^[a-z][a-z0-9_.-]{1,31}$'),
  model               text NOT NULL CHECK (model ~ '^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,99}$'),
  est_input_tokens    bigint NOT NULL CHECK (est_input_tokens >= 0),
  est_output_tokens   bigint NOT NULL CHECK (est_output_tokens >= 0),
  est_cache_read_tokens  bigint NOT NULL DEFAULT 0 CHECK (est_cache_read_tokens >= 0),
  est_cache_write_tokens bigint NOT NULL DEFAULT 0 CHECK (est_cache_write_tokens >= 0),
  est_cost_usd        numeric(20, 10) NOT NULL CHECK (est_cost_usd >= 0),
  price_id            bigint NOT NULL REFERENCES hq.model_prices(price_id),
  state               text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'settled', 'released')),
  created_at          timestamptz NOT NULL DEFAULT now(),
  expires_at          timestamptz NOT NULL,
  settled_at          timestamptz,
  event_id            bigint,
  CHECK (expires_at > created_at),
  CHECK ((state = 'active') = (settled_at IS NULL)),
  CHECK (state <> 'settled' OR event_id IS NOT NULL)
);
CREATE INDEX budget_reservations_open ON hq.budget_reservations (created_at) WHERE state = 'active';
CREATE INDEX budget_reservations_by_agent ON hq.budget_reservations (agent_id, created_at);

CREATE TABLE hq.model_usage_events (
  event_id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  provider           text NOT NULL CHECK (provider ~ '^[a-z][a-z0-9_.-]{1,31}$'),
  request_id         text NOT NULL CHECK (request_id ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
  agent_id           text NOT NULL REFERENCES hq.agents(agent_id),
  gateway            text NOT NULL CHECK (gateway IN ('TD-A', 'TD-B')),
  key_scope          text NOT NULL CHECK (key_scope IN ('domain', 'agent')),
  model              text NOT NULL CHECK (model ~ '^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,99}$'),
  input_tokens       bigint NOT NULL CHECK (input_tokens >= 0 AND input_tokens < 100000000),
  output_tokens      bigint NOT NULL CHECK (output_tokens >= 0 AND output_tokens < 100000000),
  cache_read_tokens  bigint NOT NULL CHECK (cache_read_tokens >= 0 AND cache_read_tokens < 100000000),
  cache_write_tokens bigint NOT NULL CHECK (cache_write_tokens >= 0 AND cache_write_tokens < 100000000),
  provider_ts        timestamptz NOT NULL,
  received_at        timestamptz NOT NULL DEFAULT now(),
  price_id           bigint NOT NULL REFERENCES hq.model_prices(price_id),
  price_version      text NOT NULL,
  priced_by_default  boolean NOT NULL,
  cost_usd           numeric(20, 10) NOT NULL CHECK (cost_usd >= 0),
  reservation_id     uuid REFERENCES hq.budget_reservations(reservation_id),
  tenant_id          text REFERENCES hq.tenants(tenant_id),
  task_id            uuid,
  binding_id         uuid,
  body_digest        text NOT NULL CHECK (body_digest ~ '^[0-9a-f]{64}$'),
  UNIQUE (provider, request_id),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (task_id IS NULL OR tenant_id IS NOT NULL)
);
CREATE INDEX model_usage_by_agent_time ON hq.model_usage_events (agent_id, received_at);
CREATE INDEX model_usage_by_time ON hq.model_usage_events (received_at);
CREATE TRIGGER model_usage_append_only BEFORE UPDATE OR DELETE ON hq.model_usage_events FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER model_usage_no_truncate BEFORE TRUNCATE ON hq.model_usage_events FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();
ALTER TABLE hq.budget_reservations ADD CONSTRAINT budget_reservations_event_fkey FOREIGN KEY (event_id)
  REFERENCES hq.model_usage_events(event_id);

CREATE FUNCTION hq.prices_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  RAISE EXCEPTION 'prices are versioned: add a new version instead of changing one' USING ERRCODE = 'insufficient_privilege';
END
$$;
CREATE TRIGGER prices_guard BEFORE UPDATE OR DELETE ON hq.model_prices FOR EACH ROW EXECUTE FUNCTION hq.prices_guard();

-- a reservation only moves active -> settled | released, once; its estimate and owner never change
CREATE FUNCTION hq.budget_reservations_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'reservations are never deleted' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (NEW.reservation_id, NEW.agent_id, NEW.gateway, NEW.provider, NEW.model, NEW.est_input_tokens, NEW.est_output_tokens,
      NEW.est_cache_read_tokens, NEW.est_cache_write_tokens, NEW.est_cost_usd, NEW.price_id, NEW.created_at, NEW.expires_at)
     IS DISTINCT FROM
     (OLD.reservation_id, OLD.agent_id, OLD.gateway, OLD.provider, OLD.model, OLD.est_input_tokens, OLD.est_output_tokens,
      OLD.est_cache_read_tokens, OLD.est_cache_write_tokens, OLD.est_cost_usd, OLD.price_id, OLD.created_at, OLD.expires_at) THEN
    RAISE EXCEPTION 'a reservation is immutable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF OLD.state <> 'active' OR NEW.state = 'active' THEN
    RAISE EXCEPTION 'a reservation is settled or released once' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER budget_reservations_guard BEFORE UPDATE OR DELETE ON hq.budget_reservations
  FOR EACH ROW EXECUTE FUNCTION hq.budget_reservations_guard();

-- ── the ledger every budget decision reads ─────────────────────────────────────────────────────────────────────────────
-- spent    = owner/broker usage samples + model usage events + lapsed reservations (active, past expiry), in the period;
-- reserved = active, unexpired reservations created in the period.
CREATE FUNCTION hq.budget_ledger(p_agent text) RETURNS TABLE (scope_kind text, agent_id text, period text, cap_usd numeric,
  spent_usd numeric, reserved_usd numeric, period_start timestamptz)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_day   timestamptz := hq.budget_period_start('day');
  v_month timestamptz := hq.budget_period_start('month');
BEGIN
  IF NOT (hq.is_owner() OR hq.current_agent() = p_agent) THEN
    RAISE EXCEPTION 'budget status of another agent' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY
  WITH b AS (
    SELECT b.scope_kind, b.agent_id, b.period, b.cap_usd::numeric AS cap,
           CASE b.period WHEN 'day' THEN v_day ELSE v_month END AS since
      FROM hq.budgets b WHERE b.scope_kind = 'global' OR b.agent_id = p_agent)
  SELECT b.scope_kind, b.agent_id, b.period, b.cap,
         coalesce((SELECT sum(u.cost_usd) FROM hq.usage_samples u
                    WHERE (b.scope_kind = 'global' OR u.agent_id = b.agent_id) AND u.recorded_by !~ '^agent:' AND u.at >= b.since), 0)
       + coalesce((SELECT sum(e.cost_usd) FROM hq.model_usage_events e
                    WHERE (b.scope_kind = 'global' OR e.agent_id = b.agent_id) AND e.received_at >= b.since), 0)
       + coalesce((SELECT sum(r.est_cost_usd) FROM hq.budget_reservations r
                    WHERE (b.scope_kind = 'global' OR r.agent_id = b.agent_id) AND r.state = 'active'
                      AND r.expires_at <= pg_catalog.now() AND r.created_at >= b.since), 0),
         coalesce((SELECT sum(r.est_cost_usd) FROM hq.budget_reservations r
                    WHERE (b.scope_kind = 'global' OR r.agent_id = b.agent_id) AND r.state = 'active'
                      AND r.expires_at > pg_catalog.now() AND r.created_at >= b.since), 0),
         b.since
    FROM b
   ORDER BY b.scope_kind, b.period;
END
$$;

-- budget_status (what hq.preflight and /budget/check read) now = spent of the ledger, in the budget time zone
CREATE OR REPLACE FUNCTION hq.budget_status(p_agent text) RETURNS TABLE (scope_kind text, agent_id text, period text, cap_usd numeric, spent_usd numeric)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
BEGIN
  RETURN QUERY SELECT l.scope_kind, l.agent_id, l.period, l.cap_usd, l.spent_usd FROM hq.budget_ledger(p_agent) l;
END
$$;

-- per-agent and global totals for the current day and month (owner: all agents; an agent: itself only)
CREATE FUNCTION hq.usage_summary(p_agent text) RETURNS TABLE (agent_id text, period text, period_start timestamptz, events bigint,
  input_tokens numeric, output_tokens numeric, cache_read_tokens numeric, cache_write_tokens numeric, model_cost_usd numeric,
  sample_cost_usd numeric, lapsed_usd numeric, reserved_usd numeric)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
BEGIN
  IF NOT (hq.is_owner() OR (p_agent IS NOT NULL AND hq.current_agent() = p_agent)) THEN
    RAISE EXCEPTION 'usage of another agent' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY
  WITH periods AS (SELECT 'day'::text AS period, hq.budget_period_start('day') AS since
                   UNION ALL SELECT 'month', hq.budget_period_start('month')),
       who AS (SELECT a.agent_id FROM hq.agents a WHERE p_agent IS NULL OR a.agent_id = p_agent
               UNION ALL SELECT '*' WHERE p_agent IS NULL)
  SELECT a.agent_id, pr.period, pr.since,
         (SELECT count(*) FROM hq.model_usage_events e WHERE (a.agent_id = '*' OR e.agent_id = a.agent_id) AND e.received_at >= pr.since),
         coalesce((SELECT sum(e.input_tokens) FROM hq.model_usage_events e WHERE (a.agent_id = '*' OR e.agent_id = a.agent_id) AND e.received_at >= pr.since), 0),
         coalesce((SELECT sum(e.output_tokens) FROM hq.model_usage_events e WHERE (a.agent_id = '*' OR e.agent_id = a.agent_id) AND e.received_at >= pr.since), 0),
         coalesce((SELECT sum(e.cache_read_tokens) FROM hq.model_usage_events e WHERE (a.agent_id = '*' OR e.agent_id = a.agent_id) AND e.received_at >= pr.since), 0),
         coalesce((SELECT sum(e.cache_write_tokens) FROM hq.model_usage_events e WHERE (a.agent_id = '*' OR e.agent_id = a.agent_id) AND e.received_at >= pr.since), 0),
         coalesce((SELECT sum(e.cost_usd) FROM hq.model_usage_events e WHERE (a.agent_id = '*' OR e.agent_id = a.agent_id) AND e.received_at >= pr.since), 0),
         coalesce((SELECT sum(u.cost_usd) FROM hq.usage_samples u WHERE (a.agent_id = '*' OR u.agent_id = a.agent_id)
                    AND u.recorded_by !~ '^agent:' AND u.at >= pr.since), 0),
         coalesce((SELECT sum(r.est_cost_usd) FROM hq.budget_reservations r WHERE (a.agent_id = '*' OR r.agent_id = a.agent_id)
                    AND r.state = 'active' AND r.expires_at <= pg_catalog.now() AND r.created_at >= pr.since), 0),
         coalesce((SELECT sum(r.est_cost_usd) FROM hq.budget_reservations r WHERE (a.agent_id = '*' OR r.agent_id = a.agent_id)
                    AND r.state = 'active' AND r.expires_at > pg_catalog.now() AND r.created_at >= pr.since), 0)
    FROM who a CROSS JOIN periods pr
   ORDER BY a.agent_id, pr.period;
END
$$;

-- ── row-level security and grants ──────────────────────────────────────────────────────────────────────────────────────
ALTER TABLE hq.budget_settings ENABLE ROW LEVEL SECURITY;
CREATE POLICY budget_settings_read ON hq.budget_settings FOR SELECT TO safwan_app USING (true);
CREATE POLICY budget_settings_owner ON hq.budget_settings FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.model_prices ENABLE ROW LEVEL SECURITY;
CREATE POLICY model_prices_read ON hq.model_prices FOR SELECT TO safwan_app USING (true);
CREATE POLICY model_prices_owner_insert ON hq.model_prices FOR INSERT TO safwan_app WITH CHECK (hq.is_owner());

ALTER TABLE hq.budget_reservations ENABLE ROW LEVEL SECURITY;
CREATE POLICY budget_reservations_read ON hq.budget_reservations FOR SELECT TO safwan_app
  USING (hq.is_owner() OR agent_id = hq.current_agent());
CREATE POLICY budget_reservations_insert ON hq.budget_reservations FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND agent_id = hq.current_agent() AND gateway = hq.current_gateway());
CREATE POLICY budget_reservations_update ON hq.budget_reservations FOR UPDATE TO safwan_app
  USING (NOT hq.is_broker() AND agent_id = hq.current_agent()) WITH CHECK (NOT hq.is_broker() AND agent_id = hq.current_agent());

ALTER TABLE hq.model_usage_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY model_usage_read ON hq.model_usage_events FOR SELECT TO safwan_app USING (hq.is_owner() OR agent_id = hq.current_agent());
CREATE POLICY model_usage_insert ON hq.model_usage_events FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker() AND agent_id = hq.current_agent() AND gateway = hq.current_gateway()
              AND (tenant_id IS NULL OR hq.agent_can_access(tenant_id, 'read')));

GRANT SELECT ON hq.budget_settings TO safwan_app;
GRANT UPDATE (timezone, reservation_ttl_seconds, updated_by, updated_at) ON hq.budget_settings TO safwan_app;
GRANT SELECT, INSERT ON hq.model_prices TO safwan_app;
GRANT SELECT, INSERT ON hq.budget_reservations TO safwan_app;
GRANT UPDATE (state, settled_at, event_id) ON hq.budget_reservations TO safwan_app;
GRANT SELECT, INSERT ON hq.model_usage_events TO safwan_app;

REVOKE ALL ON FUNCTION hq.budget_settings_guard(), hq.budget_period_start(text), hq.model_price(text, text), hq.prices_guard(),
  hq.budget_reservations_guard(), hq.budget_ledger(text), hq.usage_summary(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.budget_period_start(text), hq.model_price(text, text), hq.budget_ledger(text), hq.usage_summary(text)
  TO safwan_app;
