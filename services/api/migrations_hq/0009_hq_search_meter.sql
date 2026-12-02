-- HQ track 0009 (Phase 3, P2-R M7): a PERSISTENT per-agent daily meter for broker web searches.
-- Additive, HQ track only. The broker's in-memory limiter reset on every broker restart, and a query string is a bounded
-- exfiltration channel that lexical DLP cannot fully close (P2-R M7: ~60k characters per agent per day). The meter below is
-- authoritative and survives restarts: the broker CONSUMES before every provider call (one row per agent and day in the budget
-- time zone, Asia/Riyadh by default), atomically, and the call is refused once either cap would be exceeded. Owner-tunable through
-- hq.limits. Only the broker principal (which executes searches for an attested agent) may consume.
INSERT INTO hq.limits (name, value) VALUES
  ('search_queries_per_agent_per_day', 150),
  ('search_query_chars_per_agent_per_day', 12000)      -- ~ 150 typical 80-char queries; 40 maximum-length (300) ones
ON CONFLICT (name) DO NOTHING;

CREATE TABLE hq.search_usage (
  agent_id    text NOT NULL REFERENCES hq.agents(agent_id),
  day         date NOT NULL,
  queries     integer NOT NULL DEFAULT 0 CHECK (queries >= 0),
  query_chars integer NOT NULL DEFAULT 0 CHECK (query_chars >= 0),
  refused     integer NOT NULL DEFAULT 0 CHECK (refused >= 0),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (agent_id, day)
);

-- Atomic consume: allowed only when BOTH caps still hold after this query. A refusal is counted too (visible to the owner).
CREATE FUNCTION hq.search_consume(p_agent text, p_chars integer)
RETURNS TABLE (allowed boolean, queries integer, query_chars integer, max_queries integer, max_chars integer, day date)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  mq integer; mc integer; d date; cur hq.search_usage%ROWTYPE;
BEGIN
  IF NOT hq.is_broker() THEN RAISE EXCEPTION 'broker only' USING ERRCODE = 'insufficient_privilege'; END IF;
  IF p_chars IS NULL OR p_chars < 1 OR p_chars > 2000 THEN RAISE EXCEPTION 'bad query length' USING ERRCODE = 'check_violation'; END IF;
  SELECT l.value INTO mq FROM hq.limits l WHERE l.name = 'search_queries_per_agent_per_day';
  SELECT l.value INTO mc FROM hq.limits l WHERE l.name = 'search_query_chars_per_agent_per_day';
  SELECT (pg_catalog.now() AT TIME ZONE s.timezone)::date INTO d FROM hq.budget_settings s;
  INSERT INTO hq.search_usage AS u (agent_id, day) VALUES (p_agent, d) ON CONFLICT (agent_id, day) DO NOTHING;
  SELECT * INTO cur FROM hq.search_usage u WHERE u.agent_id = p_agent AND u.day = d FOR UPDATE;
  IF cur.queries + 1 > mq OR cur.query_chars + p_chars > mc THEN
    UPDATE hq.search_usage u SET refused = u.refused + 1, updated_at = pg_catalog.now() WHERE u.agent_id = p_agent AND u.day = d;
    RETURN QUERY SELECT false, cur.queries, cur.query_chars, mq, mc, d;
  ELSE
    UPDATE hq.search_usage u SET queries = u.queries + 1, query_chars = u.query_chars + p_chars, updated_at = pg_catalog.now()
     WHERE u.agent_id = p_agent AND u.day = d;
    RETURN QUERY SELECT true, cur.queries + 1, cur.query_chars + p_chars, mq, mc, d;
  END IF;
END
$$;

ALTER TABLE hq.search_usage ENABLE ROW LEVEL SECURITY;
CREATE POLICY search_usage_read ON hq.search_usage FOR SELECT TO safwan_app USING (hq.is_owner() OR agent_id = hq.current_agent());
GRANT SELECT ON hq.search_usage TO safwan_app;
REVOKE ALL ON FUNCTION hq.search_consume(text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.search_consume(text, integer) TO safwan_app;
