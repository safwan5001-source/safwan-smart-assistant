-- HQ track 0005 (P2 Track C, item 6): cross-task duplicate external operations - a tenant-scoped "business fingerprint" ledger.
-- Additive, HQ track only: 0001..0004 are applied files and are never edited. Same hardening as before: SECURITY DEFINER functions
-- pin search_path = pg_catalog, pg_temp and schema-qualify every relation; identity comes only from the verified principal settings.
--
-- Why: the effects ledger (0001/0003) makes ONE task's effect at-most-once, but the same business operation (the same invoice to
-- the same customer, the same payment of the same document) proposed by TWO tasks, or by two agents, or by main's legacy broker
-- path and an HQ task, has two different idempotency keys and two different (task, class) pairs. The fingerprint is computed by the
-- control plane (app/hq/business.py) from the normalised business fields per action family:
--   invoice / estimate / credit_note  counterparty + date + currency + total + hash of the normalised line items
--   payment                           target document + amount + date + currency
--   journal                           date + currency + normalised (account, debit, credit) lines
--   generic                           the canonical payload minus ids / notes / timestamps
-- Reserving an effect (or a legacy proposal) whose fingerprint matches, inside the family's window, an operation of the SAME TENANT
-- that is pending / in_flight / confirmed / unknown (legacy: reserved / confirmed / unknown) - in ANY task, by ANY agent - is
-- refused with 409 duplicate_business_operation, unless the OWNER created an override for exactly that (tenant, family,
-- fingerprint, payload digest[, task]): single use, expiring. Failed / not_found effects and released legacy rows do not block.

-- ── ledger ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
CREATE TABLE hq.business_fingerprints (
  tenant_id      text NOT NULL REFERENCES hq.tenants(tenant_id),
  fingerprint_id uuid NOT NULL DEFAULT gen_random_uuid(),
  kind           text NOT NULL CHECK (kind IN ('invoice', 'estimate', 'credit_note', 'payment', 'journal', 'generic')),
  fingerprint    text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
  action_class   text NOT NULL CHECK (action_class ~ '^[A-Za-z0-9_.:-]{1,80}$'),
  source         text NOT NULL CHECK (source IN ('effect', 'legacy')),
  effect_id      uuid,
  task_id        uuid,
  agent_id       text NOT NULL REFERENCES hq.agents(agent_id),
  proposal_ref   text CHECK (proposal_ref IS NULL OR proposal_ref ~ '^[A-Za-z0-9_.:/#@+=-]{1,200}$'),
  payload_digest text NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{64}$'),
  state          text CHECK (state IN ('reserved', 'confirmed', 'unknown', 'released')),   -- legacy rows; effect rows read the effect
  effect_ref     text CHECK (effect_ref IS NULL OR effect_ref ~ '^[A-Za-z0-9_.:/#@+=-]{1,200}$'),
  override_id    uuid,
  created_by     text NOT NULL CHECK (created_by ~ '^(owner|broker|agent:[a-z][a-z0-9_-]{1,31})$'),
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  resolved_by    text,
  PRIMARY KEY (tenant_id, fingerprint_id),
  FOREIGN KEY (tenant_id, effect_id) REFERENCES hq.effects(tenant_id, effect_id),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK ((source = 'effect') = (effect_id IS NOT NULL)),
  CHECK (source <> 'effect' OR (task_id IS NOT NULL AND state IS NULL AND proposal_ref IS NULL)),
  CHECK (source <> 'legacy' OR (proposal_ref IS NOT NULL AND state IS NOT NULL)),
  CHECK (state IS DISTINCT FROM 'confirmed' OR effect_ref IS NOT NULL)
);
CREATE UNIQUE INDEX business_fp_one_per_effect ON hq.business_fingerprints (tenant_id, effect_id) WHERE effect_id IS NOT NULL;
CREATE UNIQUE INDEX business_fp_one_per_proposal ON hq.business_fingerprints (tenant_id, proposal_ref) WHERE proposal_ref IS NOT NULL;
CREATE INDEX business_fp_lookup ON hq.business_fingerprints (tenant_id, kind, fingerprint, created_at);

-- owner overrides: single use, digest-bound, expiring
CREATE TABLE hq.business_overrides (
  tenant_id      text NOT NULL REFERENCES hq.tenants(tenant_id),
  override_id    uuid NOT NULL DEFAULT gen_random_uuid(),
  kind           text NOT NULL CHECK (kind IN ('invoice', 'estimate', 'credit_note', 'payment', 'journal', 'generic')),
  fingerprint    text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
  payload_digest text NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{64}$'),
  task_id        uuid,
  reason         text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 300),
  created_by     text NOT NULL CHECK (created_by ~ '^owner'),
  created_at     timestamptz NOT NULL DEFAULT now(),
  expires_at     timestamptz NOT NULL,
  used_at        timestamptz,
  used_by        text,
  PRIMARY KEY (tenant_id, override_id),
  FOREIGN KEY (tenant_id, task_id) REFERENCES hq.tasks(tenant_id, task_id),
  CHECK (expires_at > created_at AND expires_at <= created_at + interval '24 hours'),
  CHECK ((used_at IS NULL) = (used_by IS NULL))
);

-- per-family windows (seconds); the owner changes them as configuration (hq.limits is read-only for the runtime role)
INSERT INTO hq.limits (name, value) VALUES
  ('business_fp_window_seconds_invoice', 2592000),       -- 30 days: the date is part of the fingerprint anyway
  ('business_fp_window_seconds_estimate', 2592000),
  ('business_fp_window_seconds_credit_note', 2592000),
  ('business_fp_window_seconds_payment', 2592000),
  ('business_fp_window_seconds_journal', 2592000),
  ('business_fp_window_seconds_generic', 86400)          -- 24 h: a generic payload has no business date
ON CONFLICT (name) DO NOTHING;

-- ── guards ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- Identity is immutable; only a legacy row's state / effect_ref / resolved_by move, and only along:
--   reserved -> confirmed | unknown | released     broker (the executor) or owner
--   unknown  -> confirmed | released               owner only (reconciliation)
-- Effect rows never change (they read the effect's state). Nothing is ever deleted.
CREATE FUNCTION hq.business_fingerprints_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'business fingerprints are never deleted' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.source = 'legacy' AND NEW.state <> 'reserved' THEN
      RAISE EXCEPTION 'a legacy fingerprint is inserted as reserved' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF (NEW.tenant_id, NEW.fingerprint_id, NEW.kind, NEW.fingerprint, NEW.action_class, NEW.source, NEW.effect_id, NEW.task_id,
      NEW.agent_id, NEW.proposal_ref, NEW.payload_digest, NEW.override_id, NEW.created_by, NEW.created_at)
     IS DISTINCT FROM
     (OLD.tenant_id, OLD.fingerprint_id, OLD.kind, OLD.fingerprint, OLD.action_class, OLD.source, OLD.effect_id, OLD.task_id,
      OLD.agent_id, OLD.proposal_ref, OLD.payload_digest, OLD.override_id, OLD.created_by, OLD.created_at) THEN
    RAISE EXCEPTION 'a business fingerprint''s identity is immutable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF OLD.source <> 'legacy' THEN
    RAISE EXCEPTION 'an effect fingerprint follows its effect and is never updated' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NEW.state = OLD.state THEN
    IF NEW.effect_ref IS DISTINCT FROM OLD.effect_ref THEN
      RAISE EXCEPTION 'effect_ref changes only with a state transition' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF NOT ((OLD.state = 'reserved' AND NEW.state IN ('confirmed', 'unknown', 'released'))
       OR (OLD.state = 'unknown' AND NEW.state IN ('confirmed', 'released'))) THEN
    RAISE EXCEPTION 'illegal business fingerprint transition % -> %', OLD.state, NEW.state USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.state = 'unknown' AND NOT hq.is_owner() THEN
    RAISE EXCEPTION 'only the owner resolves an unknown legacy operation' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT (hq.is_owner() OR hq.is_broker()) THEN
    RAISE EXCEPTION 'legacy outcomes are recorded by the broker or the owner' USING ERRCODE = 'insufficient_privilege';
  END IF;
  NEW.updated_at := pg_catalog.now();
  RETURN NEW;
END
$$;
CREATE TRIGGER business_fingerprints_guard BEFORE INSERT OR UPDATE OR DELETE ON hq.business_fingerprints
  FOR EACH ROW EXECUTE FUNCTION hq.business_fingerprints_guard();

CREATE FUNCTION hq.business_overrides_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'overrides are never deleted' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF (NEW.tenant_id, NEW.override_id, NEW.kind, NEW.fingerprint, NEW.payload_digest, NEW.task_id, NEW.reason, NEW.created_by,
      NEW.created_at, NEW.expires_at)
     IS DISTINCT FROM
     (OLD.tenant_id, OLD.override_id, OLD.kind, OLD.fingerprint, OLD.payload_digest, OLD.task_id, OLD.reason, OLD.created_by,
      OLD.created_at, OLD.expires_at) THEN
    RAISE EXCEPTION 'an override is immutable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF OLD.used_at IS NOT NULL THEN
    RAISE EXCEPTION 'an override is single use' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER business_overrides_guard BEFORE UPDATE OR DELETE ON hq.business_overrides
  FOR EACH ROW EXECUTE FUNCTION hq.business_overrides_guard();

-- ── the blocking lookup (crosses agents: RLS would hide other agents' rows, so it is a definer that returns no content) ─────
CREATE FUNCTION hq.business_fp_window(p_kind text) RETURNS integer
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT coalesce((SELECT l.value FROM hq.limits l WHERE l.name = 'business_fp_window_seconds_' || p_kind), 2592000)
$$;

CREATE FUNCTION hq.business_fp_blocking(p_tenant text, p_kind text, p_fp text, p_exclude_effect uuid)
RETURNS TABLE (fingerprint_id uuid, source text, state text, task_id uuid, effect_id uuid, created_at timestamptz, window_seconds integer)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
  v_window integer := hq.business_fp_window(p_kind);
BEGIN
  IF NOT hq.agent_can_access(p_tenant, 'write') THEN
    RAISE EXCEPTION 'tenant not writable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN QUERY
  SELECT f.fingerprint_id, f.source, coalesce(e.state, f.state), f.task_id, f.effect_id, f.created_at, v_window
    FROM hq.business_fingerprints f
    LEFT JOIN hq.effects e ON e.tenant_id = f.tenant_id AND e.effect_id = f.effect_id
   WHERE f.tenant_id = p_tenant AND f.kind = p_kind AND f.fingerprint = p_fp
     AND f.created_at > pg_catalog.now() - pg_catalog.make_interval(secs => v_window)
     AND (p_exclude_effect IS NULL OR f.effect_id IS DISTINCT FROM p_exclude_effect)
     AND ((f.source = 'effect' AND e.state IN ('pending', 'in_flight', 'confirmed', 'unknown'))
       OR (f.source = 'legacy' AND f.state IN ('reserved', 'confirmed', 'unknown')))
   ORDER BY f.created_at
   LIMIT 1;
END
$$;

-- consume an owner override for exactly (tenant, kind, fingerprint, payload digest[, task]); NULL if none is usable
CREATE FUNCTION hq.business_override_consume(p_tenant text, p_kind text, p_fp text, p_digest text, p_task uuid) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_id  uuid;
  v_ref text := CASE WHEN hq.is_owner() THEN 'owner' WHEN hq.is_broker() THEN 'broker:' || hq.current_agent()
                     ELSE 'agent:' || hq.current_agent() END;
BEGIN
  IF NOT hq.agent_can_access(p_tenant, 'write') OR v_ref IS NULL THEN
    RAISE EXCEPTION 'tenant not writable' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT o.override_id INTO v_id FROM hq.business_overrides o
   WHERE o.tenant_id = p_tenant AND o.kind = p_kind AND o.fingerprint = p_fp AND o.payload_digest = p_digest
     AND o.used_at IS NULL AND o.expires_at > pg_catalog.now() AND (o.task_id IS NULL OR o.task_id = p_task)
   ORDER BY o.task_id NULLS LAST, o.created_at
   LIMIT 1
   FOR UPDATE;
  IF v_id IS NULL THEN
    RETURN NULL;
  END IF;
  UPDATE hq.business_overrides o SET used_at = pg_catalog.now(), used_by = v_ref
   WHERE o.tenant_id = p_tenant AND o.override_id = v_id AND o.used_at IS NULL;
  RETURN v_id;
END
$$;

-- ── row-level security and grants ──────────────────────────────────────────────────────────────────────────────────────
ALTER TABLE hq.business_fingerprints ENABLE ROW LEVEL SECURITY;
CREATE POLICY business_fp_read ON hq.business_fingerprints FOR SELECT TO safwan_app
  USING (hq.is_owner() OR (agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'read')));
CREATE POLICY business_fp_insert ON hq.business_fingerprints FOR INSERT TO safwan_app
  WITH CHECK (hq.is_owner() OR (agent_id = hq.current_agent() AND NOT hq.is_overseer() AND hq.agent_can_access(tenant_id, 'write')));
CREATE POLICY business_fp_update ON hq.business_fingerprints FOR UPDATE TO safwan_app
  USING (hq.is_owner() OR (hq.is_broker() AND agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'write')))
  WITH CHECK (hq.is_owner() OR (hq.is_broker() AND agent_id = hq.current_agent() AND hq.agent_can_access(tenant_id, 'write')));

ALTER TABLE hq.business_overrides ENABLE ROW LEVEL SECURITY;
CREATE POLICY business_overrides_owner_read ON hq.business_overrides FOR SELECT TO safwan_app USING (hq.is_owner());
CREATE POLICY business_overrides_owner_insert ON hq.business_overrides FOR INSERT TO safwan_app WITH CHECK (hq.is_owner());

GRANT SELECT, INSERT ON hq.business_fingerprints TO safwan_app;
GRANT UPDATE (state, effect_ref, resolved_by, updated_at) ON hq.business_fingerprints TO safwan_app;
GRANT SELECT, INSERT ON hq.business_overrides TO safwan_app;   -- consumed only through hq.business_override_consume

REVOKE ALL ON FUNCTION hq.business_fingerprints_guard(), hq.business_overrides_guard(), hq.business_fp_window(text),
  hq.business_fp_blocking(text, text, text, uuid), hq.business_override_consume(text, text, text, text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION hq.business_fp_window(text), hq.business_fp_blocking(text, text, text, uuid),
  hq.business_override_consume(text, text, text, text, uuid) TO safwan_app;
