-- HQ track 0008 (Phase 3, DEC-29 / DEC-24 / DEC-30): the quota sentinel — subscription pools, priority classes, limit signals.
-- Additive, HQ track only: 0001..0007 are applied files and are never edited. Same hardening as before (RLS, definer functions
-- with a fixed search_path, nothing granted to PUBLIC, append-only signal log).
--
-- Why: a subscription pool (Claude Max via claude-cli, ChatGPT/Codex via OAuth) has NO readable remaining quota; OpenClaw only
-- learns of exhaustion when a call fails. Development (Claude Code) shares the Claude Max pool with production. The sentinel turns
-- failure signals and provider-reported usage into a pool state and a per-class decision, so that development and background work
-- yield first and BASHT (class C0) is never starved or blocked.
--
--   * hq.quota_pools          one row per pool: billing kind, the provider ids that draw from it, whether it may be used at all
--                             (paid API pools start NOT allowed: no silent pay-per-use), the window, an OPTIONAL calibrated or
--                             owner-set capacity (tokens per window; NULL = unknown, then only failure signals drive the state),
--                             and the last stored state (for alert de-duplication).
--   * hq.quota_agent_classes  agent -> priority class (C0 BASHT interactive .. C4 development) and its ordered pools.
--   * hq.quota_settings       one row: thresholds (warn / throttle / critical %), development shares of P1/P2, default reset spans.
--   * hq.quota_signals        append-only log of signals: limit hits (with the parsed reset instant), probe results, owner resets,
--                             development usage reports. Never stores provider error text (only its sha256).
-- State changes go ONLY through hq.quota_apply_signal(): an exhaustion can only be EXTENDED by a later limit signal; recovery
-- needs a successful probe AFTER exhausted_until, or the owner.

-- ── pools ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.quota_pools (
  pool_id          text PRIMARY KEY CHECK (pool_id ~ '^P[1-9]$'),
  label            text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 120),
  billing          text NOT NULL CHECK (billing IN ('subscription', 'api', 'local')),
  providers        text[] NOT NULL CHECK (cardinality(providers) BETWEEN 1 AND 16),
  allowed          boolean NOT NULL,
  window_seconds   integer NOT NULL DEFAULT 18000 CHECK (window_seconds BETWEEN 600 AND 2592000),
  capacity_tokens  bigint CHECK (capacity_tokens IS NULL OR capacity_tokens > 0),
  capacity_source  text NOT NULL DEFAULT 'unknown' CHECK (capacity_source IN ('unknown', 'calibrated', 'owner')),
  state            text NOT NULL DEFAULT 'ok' CHECK (state IN ('ok', 'warn', 'throttle', 'critical', 'exhausted')),
  exhausted_until  timestamptz,
  state_reason     text CHECK (state_reason IS NULL OR length(state_reason) <= 200),
  state_changed_at timestamptz NOT NULL DEFAULT now(),
  updated_by       text NOT NULL DEFAULT 'seed',
  CHECK (billing <> 'api' OR NOT allowed OR updated_by <> 'seed'),            -- a seeded paid pool is never allowed
  CHECK ((state = 'exhausted') = (exhausted_until IS NOT NULL))
);
INSERT INTO hq.quota_pools (pool_id, label, billing, providers, allowed, window_seconds) VALUES
  ('P1', 'Claude Max subscription (claude-cli) - shared with development', 'subscription', ARRAY['claude-cli', 'anthropic'], true, 18000),
  ('P2', 'ChatGPT / Codex subscription (OAuth)',                           'subscription', ARRAY['openai', 'codex', 'openai-codex'], true, 18000),
  ('P3', 'Paid API keys (pay-per-use) - excluded until an owner decision', 'api', ARRAY['anthropic-api', 'openai-api'], false, 86400),
  ('P4', 'Local models (no external cost)',                                'local', ARRAY['ollama', 'llama-cpp', 'local'], true, 86400);

-- ── classes ────────────────────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.quota_agent_classes (
  agent_id   text PRIMARY KEY REFERENCES hq.agents(agent_id),
  class      text NOT NULL CHECK (class IN ('C0', 'C1', 'C2', 'C3', 'C4')),
  pools      text[] NOT NULL CHECK (cardinality(pools) BETWEEN 1 AND 4),
  updated_by text NOT NULL DEFAULT 'seed',
  updated_at timestamptz NOT NULL DEFAULT now()
);
-- Seeded from the live inventory of 2026-12-01: BASHT's primary is the ChatGPT subscription (P2) with Claude Max (P1) as fallback.
INSERT INTO hq.quota_agent_classes (agent_id, class, pools)
SELECT a.agent_id,
       CASE WHEN a.agent_id = 'main' THEN 'C0' WHEN a.trust_domain = 'TD-B' THEN 'C1' ELSE 'C2' END,
       ARRAY['P2', 'P1']
FROM hq.agents a;

-- ── settings ───────────────────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.quota_settings (
  singleton              boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  warn_pct               integer NOT NULL DEFAULT 60 CHECK (warn_pct BETWEEN 10 AND 95),
  throttle_pct           integer NOT NULL DEFAULT 80 CHECK (throttle_pct BETWEEN 20 AND 98),
  critical_pct           integer NOT NULL DEFAULT 90 CHECK (critical_pct BETWEEN 30 AND 99),
  dev_share_p1_pct       integer NOT NULL DEFAULT 40 CHECK (dev_share_p1_pct BETWEEN 0 AND 100),
  dev_share_p2_pct       integer NOT NULL DEFAULT 20 CHECK (dev_share_p2_pct BETWEEN 0 AND 100),
  default_reset_seconds  integer NOT NULL DEFAULT 18000 CHECK (default_reset_seconds BETWEEN 60 AND 2592000),
  updated_by             text NOT NULL DEFAULT 'seed',
  updated_at             timestamptz NOT NULL DEFAULT now(),
  CHECK (warn_pct < throttle_pct AND throttle_pct < critical_pct)
);
INSERT INTO hq.quota_settings (singleton) VALUES (true);

-- ── signals (append-only) ──────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.quota_signals (
  signal_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  pool_id        text NOT NULL REFERENCES hq.quota_pools(pool_id),
  kind           text NOT NULL CHECK (kind IN ('limit', 'probe_ok', 'probe_fail', 'owner_reset', 'dev_report')),
  agent_id       text REFERENCES hq.agents(agent_id),
  run_kind       text CHECK (run_kind IS NULL OR run_kind IN ('interactive', 'task', 'background', 'dev')),
  window_kind    text CHECK (window_kind IS NULL OR window_kind IN ('5h', 'daily', 'weekly', 'monthly', 'unknown')),
  reset_at       timestamptz,
  reset_source   text CHECK (reset_source IS NULL OR reset_source IN ('provider_text', 'retry_after', 'default')),
  dev_tokens     bigint CHECK (dev_tokens IS NULL OR (dev_tokens >= 0 AND dev_tokens < 1000000000)),
  excerpt_sha256 text CHECK (excerpt_sha256 IS NULL OR excerpt_sha256 ~ '^[0-9a-f]{64}$'),
  principal      text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  CHECK (kind <> 'limit' OR reset_at IS NOT NULL),
  CHECK (kind <> 'dev_report' OR dev_tokens IS NOT NULL)
);
CREATE INDEX quota_signals_by_pool_time ON hq.quota_signals (pool_id, created_at);
CREATE TRIGGER quota_signals_append_only BEFORE UPDATE OR DELETE ON hq.quota_signals FOR EACH ROW EXECUTE FUNCTION hq.append_only();
CREATE TRIGGER quota_signals_no_truncate BEFORE TRUNCATE ON hq.quota_signals FOR EACH STATEMENT EXECUTE FUNCTION hq.append_only();

-- ── the only path that changes a pool's exhaustion ─────────────────────────────────────────────────────────────────────
-- Returns the pool row after the change and whether the stored state changed (for one alert per transition).
CREATE FUNCTION hq.quota_apply_signal(p_pool text, p_kind text, p_reset_at timestamptz, p_reason text, p_by text,
                                      p_calibrate boolean DEFAULT false)
RETURNS TABLE (pool_id text, state text, exhausted_until timestamptz, changed boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  cur hq.quota_pools%ROWTYPE;
  new_state text;
  new_until timestamptz;
  used bigint;
  calib bigint;
BEGIN
  IF hq.is_broker() THEN RAISE EXCEPTION 'broker may not change quota state' USING ERRCODE = 'insufficient_privilege'; END IF;
  IF p_kind = 'owner_reset' AND NOT hq.is_owner() THEN
    RAISE EXCEPTION 'owner only' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT hq.is_owner() AND hq.current_agent() IS NULL THEN
    RAISE EXCEPTION 'no principal' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT * INTO cur FROM hq.quota_pools q WHERE q.pool_id = p_pool FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'unknown pool' USING ERRCODE = 'foreign_key_violation'; END IF;
  new_state := cur.state; new_until := cur.exhausted_until;
  IF p_kind = 'limit' THEN
    IF p_reset_at IS NULL OR p_reset_at <= pg_catalog.now() OR p_reset_at > pg_catalog.now() + interval '31 days' THEN
      RAISE EXCEPTION 'reset instant out of range' USING ERRCODE = 'check_violation';
    END IF;
    new_state := 'exhausted';
    new_until := GREATEST(COALESCE(cur.exhausted_until, p_reset_at), p_reset_at);   -- only ever extended
    -- Calibration (only on the FIRST limit of an exhaustion, never over an owner-set capacity): the tokens visible to the CP in
    -- the window before the hit. Usage the CP cannot see (unreported development) makes this LOWER than the real capacity, so
    -- thresholds trip EARLIER, never later. Ignored below 50k tokens (a hit right after someone else drained the window).
    IF p_calibrate AND cur.state <> 'exhausted' AND cur.capacity_source <> 'owner' THEN
      SELECT u.model_tokens + u.dev_tokens INTO used FROM hq.quota_window_usage(p_pool) u;
      IF used >= 50000 THEN
        calib := CASE WHEN cur.capacity_tokens IS NULL THEN used ELSE (cur.capacity_tokens + used) / 2 END;
      END IF;
    END IF;
  ELSIF p_kind = 'probe_ok' THEN
    IF cur.state = 'exhausted' AND cur.exhausted_until > pg_catalog.now() THEN
      NULL;                                                                    -- too early: a probe cannot shorten an exhaustion
    ELSIF cur.state = 'exhausted' THEN
      new_state := 'ok'; new_until := NULL;
    END IF;
  ELSIF p_kind = 'owner_reset' THEN
    new_state := 'ok'; new_until := NULL;
  ELSIF p_kind IN ('probe_fail', 'dev_report') THEN
    NULL;
  ELSIF p_kind IN ('ok', 'warn', 'throttle', 'critical') THEN                  -- usage-derived level (never ends an exhaustion)
    IF cur.state <> 'exhausted' THEN new_state := p_kind; END IF;
  ELSE
    RAISE EXCEPTION 'unknown signal kind' USING ERRCODE = 'check_violation';
  END IF;
  IF new_state IS DISTINCT FROM cur.state OR new_until IS DISTINCT FROM cur.exhausted_until OR calib IS NOT NULL THEN
    UPDATE hq.quota_pools q SET state = new_state, exhausted_until = new_until, state_reason = left(p_reason, 200),
           capacity_tokens = COALESCE(calib, q.capacity_tokens),
           capacity_source = CASE WHEN calib IS NOT NULL THEN 'calibrated' ELSE q.capacity_source END,
           state_changed_at = CASE WHEN new_state IS DISTINCT FROM cur.state THEN pg_catalog.now() ELSE q.state_changed_at END,
           updated_by = left(p_by, 60)
     WHERE q.pool_id = p_pool;
  END IF;
  RETURN QUERY SELECT p_pool, new_state, new_until, (new_state IS DISTINCT FROM cur.state);
END
$$;

-- tokens drawn from a pool inside its current window: provider-reported model events of every agent + development reports
CREATE FUNCTION hq.quota_window_usage(p_pool text) RETURNS TABLE (pool_id text, window_seconds integer, model_tokens bigint,
  dev_tokens bigint, by_agent jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  WITH p AS (SELECT * FROM hq.quota_pools q WHERE q.pool_id = p_pool),
  ev AS (
    SELECT e.agent_id, sum(e.input_tokens + e.output_tokens + e.cache_write_tokens)::bigint AS t
      FROM hq.model_usage_events e, p
     WHERE e.provider = ANY (p.providers) AND e.received_at > pg_catalog.now() - make_interval(secs => p.window_seconds)
     GROUP BY e.agent_id),
  dv AS (
    SELECT COALESCE(sum(s.dev_tokens), 0)::bigint AS t FROM hq.quota_signals s, p
     WHERE s.pool_id = p.pool_id AND s.kind = 'dev_report' AND s.created_at > pg_catalog.now() - make_interval(secs => p.window_seconds))
  SELECT p.pool_id, p.window_seconds, COALESCE((SELECT sum(t) FROM ev), 0)::bigint, (SELECT t FROM dv),
         COALESCE((SELECT jsonb_object_agg(agent_id, t) FROM ev), '{}'::jsonb)
    FROM p
$$;

-- P3-R H2: how many DISTINCT agents reported a limit on this pool recently (agents cannot read each other's signals: RLS).
CREATE FUNCTION hq.quota_limit_reporters(p_pool text, p_window interval) RETURNS integer
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT count(DISTINCT s.agent_id)::integer FROM hq.quota_signals s
   WHERE s.pool_id = p_pool AND s.kind = 'limit' AND s.agent_id IS NOT NULL AND s.created_at > pg_catalog.now() - p_window
$$;

-- ── row-level security ─────────────────────────────────────────────────────────────────────────────────────────────────
ALTER TABLE hq.quota_pools ENABLE ROW LEVEL SECURITY;
CREATE POLICY quota_pools_read ON hq.quota_pools FOR SELECT TO safwan_app USING (true);
CREATE POLICY quota_pools_owner ON hq.quota_pools FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.quota_agent_classes ENABLE ROW LEVEL SECURITY;
CREATE POLICY quota_classes_read ON hq.quota_agent_classes FOR SELECT TO safwan_app USING (true);
CREATE POLICY quota_classes_owner ON hq.quota_agent_classes FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.quota_settings ENABLE ROW LEVEL SECURITY;
CREATE POLICY quota_settings_read ON hq.quota_settings FOR SELECT TO safwan_app USING (true);
CREATE POLICY quota_settings_owner ON hq.quota_settings FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

ALTER TABLE hq.quota_signals ENABLE ROW LEVEL SECURITY;
CREATE POLICY quota_signals_read ON hq.quota_signals FOR SELECT TO safwan_app USING (hq.is_owner());
CREATE POLICY quota_signals_insert ON hq.quota_signals FOR INSERT TO safwan_app
  WITH CHECK (NOT hq.is_broker()
              AND (hq.is_owner() OR (agent_id = hq.current_agent() AND kind IN ('limit', 'probe_ok', 'probe_fail')))
              AND (kind NOT IN ('owner_reset', 'dev_report') OR hq.is_owner()));

GRANT SELECT ON hq.quota_pools, hq.quota_agent_classes, hq.quota_settings TO safwan_app;
GRANT UPDATE (allowed, providers, window_seconds, capacity_tokens, capacity_source, updated_by) ON hq.quota_pools TO safwan_app;
GRANT UPDATE (class, pools, updated_by, updated_at) ON hq.quota_agent_classes TO safwan_app;
GRANT UPDATE (warn_pct, throttle_pct, critical_pct, dev_share_p1_pct, dev_share_p2_pct, default_reset_seconds, updated_by, updated_at)
  ON hq.quota_settings TO safwan_app;
GRANT SELECT, INSERT ON hq.quota_signals TO safwan_app;

REVOKE ALL ON FUNCTION hq.quota_apply_signal(text, text, timestamptz, text, text, boolean), hq.quota_window_usage(text),
  hq.quota_limit_reporters(text, interval) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.quota_apply_signal(text, text, timestamptz, text, text, boolean), hq.quota_window_usage(text),
  hq.quota_limit_reporters(text, interval) TO safwan_app;
