-- HQ track 0007 (P2 Track C, items 8 and 7): temporary egress domain grants for safe external search, and the owner-only
-- knowledge seed import with a leak check. Additive, HQ track only: 0001..0006 are applied files and are never edited.
-- Same hardening as before: SECURITY DEFINER functions pin search_path = pg_catalog, pg_temp, schema-qualify every relation and
-- take identity only from the verified principal settings.

-- ── egress: categories (pre-approved, owner-managed) ──────────────────────────────────────────────────────────────────
-- Seeded with the engine's curated R2.3 allowlists (broker/hq/lib/hq-egress.mjs OFFICIAL_SAUDI_DOMAINS / RESEARCH_DOMAINS and
-- DEFAULT_AGENT_EGRESS), so the control plane and the broker start from the same lists. A domain inside a category the agent
-- belongs to is pre-approved (subdomains included, as in the engine); anything else needs a grant the OWNER approves.
CREATE TABLE hq.egress_categories (
  category    text PRIMARY KEY CHECK (category ~ '^[a-z][a-z0-9_-]{1,31}$'),
  description text NOT NULL CHECK (length(btrim(description)) BETWEEN 1 AND 200),
  created_by  text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE hq.egress_category_domains (
  category text NOT NULL REFERENCES hq.egress_categories(category),
  domain   text NOT NULL CHECK (length(domain) BETWEEN 4 AND 253
                                AND domain ~ '^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z]{2,63}|xn--[a-z0-9-]{1,59})$'),
  PRIMARY KEY (category, domain)
);
CREATE TABLE hq.egress_category_agents (
  category text NOT NULL REFERENCES hq.egress_categories(category),
  agent_id text NOT NULL REFERENCES hq.agents(agent_id) CHECK (agent_id <> 'main'),   -- main's egress is outside the policy (DEC-18)
  PRIMARY KEY (category, agent_id)
);
INSERT INTO hq.egress_categories (category, description, created_by) VALUES
  ('official', 'Government / regulatory sources and the system-of-record vendor docs (engine R2.3 list)', 'seed'),
  ('research', 'Security, engineering, platform and ad-policy documentation (engine R2.3 list)', 'seed');
INSERT INTO hq.egress_category_domains (category, domain) VALUES
  ('official', 'zatca.gov.sa'), ('official', 'mc.gov.sa'), ('official', 'sdaia.gov.sa'), ('official', 'gosi.gov.sa'),
  ('official', 'hrsd.gov.sa'), ('official', 'sama.gov.sa'), ('official', 'docs.daftra.com'),
  ('research', 'owasp.org'), ('research', 'nist.gov'), ('research', 'mitre.org'), ('research', 'cisa.gov'), ('research', 'first.org'),
  ('research', 'ietf.org'), ('research', 'rfc-editor.org'), ('research', 'w3.org'), ('research', 'docs.github.com'),
  ('research', 'developer.mozilla.org'), ('research', 'nodejs.org'), ('research', 'docs.npmjs.com'), ('research', 'docs.railway.com'),
  ('research', 'docs.openclaw.ai'), ('research', 'docs.daftra.com'), ('research', 'docs.daftara.dev'),
  ('research', 'transparency.meta.com'), ('research', 'developers.facebook.com'), ('research', 'support.google.com'),
  ('research', 'ads.tiktok.com'), ('research', 'businesshelp.snapchat.com'), ('research', 'business.x.com');
INSERT INTO hq.egress_category_agents (category, agent_id) VALUES
  ('official', 'mizan'), ('official', 'miyar'),
  ('research', 'rawaj'), ('research', 'mimar'), ('research', 'ibdaa'), ('research', 'haseen');

-- ── egress: temporary domain grants ───────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.egress_grants (
  grant_id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  agent_id           text NOT NULL REFERENCES hq.agents(agent_id) CHECK (agent_id <> 'main'),
  domain             text NOT NULL CHECK (length(domain) BETWEEN 4 AND 253
                                          AND domain ~ '^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z]{2,63}|xn--[a-z0-9-]{1,59})$'),
  include_subdomains boolean NOT NULL DEFAULT false,
  tenant_id          text REFERENCES hq.tenants(tenant_id),
  task_id            uuid,
  reason             text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 300),
  status             text NOT NULL CHECK (status IN ('requested', 'approved', 'denied', 'revoked')),
  category           text REFERENCES hq.egress_categories(category),
  ttl_seconds        integer NOT NULL CHECK (ttl_seconds BETWEEN 60 AND 604800),     -- at most 7 days (DEC-17: always time-boxed)
  requested_by       text NOT NULL CHECK (requested_by ~ '^(owner|agent:[a-z][a-z0-9_-]{1,31})'),
  requested_at       timestamptz NOT NULL DEFAULT now(),
  decided_by         text CHECK (decided_by IS NULL OR decided_by ~ '^(owner|category:[a-z][a-z0-9_-]{1,31}$)'),
  decided_at         timestamptz,
  valid_until        timestamptz,
  revoked_by         text,
  revoked_at         timestamptz,
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (task_id IS NULL OR tenant_id IS NOT NULL),
  CHECK ((status IN ('approved', 'denied', 'revoked')) = (decided_by IS NOT NULL AND decided_at IS NOT NULL)),
  CHECK ((status IN ('approved', 'revoked')) = (valid_until IS NOT NULL)),
  CHECK ((status = 'revoked') = (revoked_at IS NOT NULL)),
  CHECK (category IS NULL OR decided_by = 'category:' || category),
  CHECK (valid_until IS NULL OR valid_until <= decided_at + interval '7 days')
);
CREATE INDEX egress_grants_lookup ON hq.egress_grants (agent_id, domain) WHERE status = 'approved';
CREATE INDEX egress_grants_by_agent_time ON hq.egress_grants (agent_id, requested_at);
INSERT INTO hq.limits (name, value) VALUES ('egress_requests_per_agent_per_hour', 20) ON CONFLICT (name) DO NOTHING;

-- identity immutable; requested -> approved | denied (owner); approved -> revoked (owner). Category approvals exist only as
-- inserts by hq.egress_request (a definer), never as an update.
CREATE FUNCTION hq.egress_grants_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'egress grants are never deleted' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (NEW.grant_id, NEW.agent_id, NEW.domain, NEW.include_subdomains, NEW.tenant_id, NEW.task_id, NEW.reason, NEW.category,
      NEW.requested_by, NEW.requested_at)
     IS DISTINCT FROM
     (OLD.grant_id, OLD.agent_id, OLD.domain, OLD.include_subdomains, OLD.tenant_id, OLD.task_id, OLD.reason, OLD.category,
      OLD.requested_by, OLD.requested_at) THEN
    RAISE EXCEPTION 'an egress grant''s identity is immutable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the owner decides or revokes an egress grant' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT ((OLD.status = 'requested' AND NEW.status IN ('approved', 'denied') AND NEW.decided_by ~ '^owner')
       OR (OLD.status = 'approved' AND NEW.status = 'revoked' AND NEW.decided_by = OLD.decided_by
           AND NEW.valid_until = OLD.valid_until)) THEN
    RAISE EXCEPTION 'illegal egress grant transition % -> %', OLD.status, NEW.status USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER egress_grants_guard BEFORE UPDATE OR DELETE ON hq.egress_grants FOR EACH ROW EXECUTE FUNCTION hq.egress_grants_guard();

-- request (agents incl. overseers, for THEMSELVES; the owner for any agent): pre-approved when a category the agent belongs to
-- covers the domain, else `requested` until the owner decides. Rate-limited per agent.
CREATE FUNCTION hq.egress_request(p_agent text, p_domain text, p_subdomains boolean, p_reason text, p_tenant text, p_task uuid,
                                  p_ttl integer) RETURNS TABLE (grant_id uuid, status text, category text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_owner boolean := hq.is_owner();
  v_me    text := hq.current_agent();
  v_cat   text;
  v_limit integer;
  v_id    uuid;
  v_by    text;
BEGIN
  IF hq.is_broker() OR NOT (v_owner OR (v_me IS NOT NULL AND v_me = p_agent)) THEN
    RAISE EXCEPTION 'agents request egress for themselves' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_agent = 'main' THEN
    RAISE EXCEPTION 'main is outside the egress policy' USING ERRCODE = 'HQ422';
  END IF;
  IF p_task IS NOT NULL AND NOT EXISTS (SELECT 1 FROM hq.tasks t WHERE t.tenant_id = p_tenant AND t.task_id = p_task
                                          AND t.assignee = p_agent) THEN
    RAISE EXCEPTION 'task not assigned to the agent' USING ERRCODE = 'HQ409';
  END IF;
  IF p_tenant IS NOT NULL AND NOT EXISTS (SELECT 1 FROM hq.agent_tenant_access x WHERE x.agent_id = p_agent AND x.tenant_id = p_tenant) THEN
    RAISE EXCEPTION 'agent has no access to the tenant' USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(726202407, pg_catalog.hashtext(p_agent));
  IF NOT v_owner THEN
    v_limit := coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'egress_requests_per_agent_per_hour'), 20);
    IF (SELECT count(*) FROM hq.egress_grants g WHERE g.agent_id = p_agent AND g.requested_at > pg_catalog.now() - interval '1 hour')
       >= v_limit THEN
      RAISE EXCEPTION 'egress request rate limit' USING ERRCODE = 'HQ429';
    END IF;
  END IF;
  SELECT a.category INTO v_cat FROM hq.egress_category_agents a JOIN hq.egress_category_domains d ON d.category = a.category
   WHERE a.agent_id = p_agent AND (p_domain = d.domain OR pg_catalog.right(p_domain, pg_catalog.length(d.domain) + 1) = '.' || d.domain)
   ORDER BY a.category LIMIT 1;
  v_by := CASE WHEN v_owner THEN 'owner:' || pg_catalog.current_setting('hq.owner_ref', true) ELSE 'agent:' || v_me END;
  IF v_cat IS NOT NULL AND NOT p_subdomains THEN
    INSERT INTO hq.egress_grants (agent_id, domain, include_subdomains, tenant_id, task_id, reason, status, category, ttl_seconds,
                                  requested_by, decided_by, decided_at, valid_until)
    VALUES (p_agent, p_domain, p_subdomains, p_tenant, p_task, p_reason, 'approved', v_cat, p_ttl, v_by, 'category:' || v_cat,
            pg_catalog.now(), pg_catalog.now() + pg_catalog.make_interval(secs => p_ttl))
    RETURNING egress_grants.grant_id INTO v_id;
    RETURN QUERY SELECT v_id, 'approved'::text, v_cat;
    RETURN;
  END IF;
  INSERT INTO hq.egress_grants (agent_id, domain, include_subdomains, tenant_id, task_id, reason, status, ttl_seconds, requested_by)
  VALUES (p_agent, p_domain, p_subdomains, p_tenant, p_task, p_reason, 'requested', p_ttl, v_by)
  RETURNING egress_grants.grant_id INTO v_id;
  RETURN QUERY SELECT v_id, 'requested'::text, NULL::text;
END
$$;

ALTER TABLE hq.egress_categories ENABLE ROW LEVEL SECURITY;
CREATE POLICY egress_categories_read ON hq.egress_categories FOR SELECT TO safwan_app USING (true);
CREATE POLICY egress_categories_owner ON hq.egress_categories FOR INSERT TO safwan_app WITH CHECK (hq.is_owner());
ALTER TABLE hq.egress_category_domains ENABLE ROW LEVEL SECURITY;
CREATE POLICY egress_category_domains_read ON hq.egress_category_domains FOR SELECT TO safwan_app USING (true);
CREATE POLICY egress_category_domains_owner ON hq.egress_category_domains FOR ALL TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());
ALTER TABLE hq.egress_category_agents ENABLE ROW LEVEL SECURITY;
CREATE POLICY egress_category_agents_read ON hq.egress_category_agents FOR SELECT TO safwan_app USING (true);
CREATE POLICY egress_category_agents_owner ON hq.egress_category_agents FOR ALL TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());
ALTER TABLE hq.egress_grants ENABLE ROW LEVEL SECURITY;
CREATE POLICY egress_grants_read ON hq.egress_grants FOR SELECT TO safwan_app USING (hq.is_owner() OR agent_id = hq.current_agent());
CREATE POLICY egress_grants_owner_update ON hq.egress_grants FOR UPDATE TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());

GRANT SELECT, INSERT ON hq.egress_categories TO safwan_app;
GRANT SELECT, INSERT, DELETE ON hq.egress_category_domains, hq.egress_category_agents TO safwan_app;
GRANT SELECT ON hq.egress_grants TO safwan_app;                 -- inserts only through hq.egress_request
GRANT UPDATE (status, decided_by, decided_at, valid_until, revoked_by, revoked_at) ON hq.egress_grants TO safwan_app;

-- ── knowledge seed import (owner only) ──────────────────────────────────────────────────────────────────────────────────
ALTER TABLE hq.knowledge_records ADD COLUMN seed_key text CHECK (seed_key IS NULL OR seed_key ~ '^[a-z0-9][a-z0-9_.:-]{1,99}$');
ALTER TABLE hq.knowledge_records ADD COLUMN seed_batch uuid;
ALTER TABLE hq.knowledge_records ADD COLUMN content_sha256 text CHECK (content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$');
ALTER TABLE hq.knowledge_records ADD CONSTRAINT knowledge_seed_fields CHECK ((seed_key IS NULL) = (seed_batch IS NULL)
                                                                             AND (seed_key IS NULL) = (content_sha256 IS NULL));
CREATE UNIQUE INDEX knowledge_seed_version ON hq.knowledge_records ((coalesce(tenant_id, '')), seed_key, version)
  WHERE seed_key IS NOT NULL;

CREATE TABLE hq.knowledge_imports (
  batch_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  label        text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 120),
  imported_by  text NOT NULL CHECK (imported_by ~ '^owner'),
  imported_at  timestamptz NOT NULL DEFAULT now(),
  records      integer NOT NULL CHECK (records >= 0),
  inserted     integer NOT NULL CHECK (inserted >= 0),
  unchanged    integer NOT NULL CHECK (unchanged >= 0),
  retired      integer NOT NULL CHECK (retired >= 0)
);
-- owner-registered markers the leak check refuses: canaries (honeytokens; never in any knowledge record) and tenant identifiers
-- (VAT / CR numbers, account names ...: never in a GLOBAL record, nor in another tenant's record). Owner-only, never exported.
CREATE TABLE hq.knowledge_leak_markers (
  marker_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id  text REFERENCES hq.tenants(tenant_id),
  kind       text NOT NULL CHECK (kind IN ('canary', 'identifier')),
  value      text NOT NULL CHECK (length(value) BETWEEN 4 AND 200),
  created_by text NOT NULL CHECK (created_by ~ '^owner'),
  created_at timestamptz NOT NULL DEFAULT now(),
  CHECK (kind = 'canary' OR tenant_id IS NOT NULL)
);
CREATE TRIGGER knowledge_imports_append_only BEFORE UPDATE OR DELETE ON hq.knowledge_imports FOR EACH ROW EXECUTE FUNCTION hq.append_only();
ALTER TABLE hq.knowledge_imports ENABLE ROW LEVEL SECURITY;
CREATE POLICY knowledge_imports_owner ON hq.knowledge_imports FOR ALL TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());
ALTER TABLE hq.knowledge_leak_markers ENABLE ROW LEVEL SECURITY;
CREATE POLICY knowledge_leak_markers_owner ON hq.knowledge_leak_markers FOR ALL TO safwan_app USING (hq.is_owner()) WITH CHECK (hq.is_owner());
GRANT SELECT, INSERT ON hq.knowledge_imports TO safwan_app;
GRANT SELECT, INSERT ON hq.knowledge_leak_markers TO safwan_app;

REVOKE ALL ON FUNCTION hq.egress_grants_guard(),
  hq.egress_request(text, text, boolean, text, text, uuid, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.egress_request(text, text, boolean, text, text, uuid, integer) TO safwan_app;
