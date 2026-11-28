-- 0007_basht_threads (BASHT batch 4, P2-B4-2): independent conversations ("threads") and the durable record of every thread send.
-- Additive only (expand step of expand/contract): two NEW tables, their policies, grants and triggers, and one read-only SECURITY
-- DEFINER predicate. No existing table, column, policy, grant or function is changed, and no row of an existing table is written.
-- Nothing here is used until the API's BASHT_THREADS flag is on (app/basht_threads.py); with it off the API never reads these tables.
--
-- Locks: the new tables reference `accounts`, so creating them takes a brief SHARE ROW EXCLUSIVE lock on `accounts` (it blocks
-- account INSERT/UPDATE/DELETE, never reads, for the length of this transaction: milliseconds). lock_timeout makes the migration
-- FAIL instead of queueing behind a long transaction (and making every later account write queue behind it). Re-running it takes
-- no lock on any PRE-EXISTING table (every step is IF NOT EXISTS / OR REPLACE / guarded); it does take brief locks on its own two
-- tables (ALTER TABLE … ENABLE/FORCE ROW LEVEL SECURITY and CREATE OR REPLACE TRIGGER lock basht_threads / basht_sends).
--
-- Idempotent: the runner applies it once (checksum, schema_migrations). Run again by hand, every statement changes nothing, and the last
-- block refuses (rolling the whole file back) if a table of the same name exists with a different shape.
SET LOCAL lock_timeout = '5s';

-- Is `p_account` the APPROVED OWNER account? The same rule as auth_ensure_owner() (0005), which every owner login goes through:
-- the oldest account that is not disabled. Read-only, returns one bit, creates nothing. Used by the INSERT policy below so that the
-- one legacy conversation (the existing app conversation, engine key agent:main:app:owner) can only ever be claimed by the owner,
-- never by "the first account that asks". NULL / no owner (no account, or every account disabled) = false: fail closed.
CREATE OR REPLACE FUNCTION basht_is_owner(p_account uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT COALESCE(p_account = (SELECT a.id FROM public.accounts a WHERE a.disabled_at IS NULL ORDER BY a.created_at, a.id LIMIT 1), false)
$$;
REVOKE ALL ON FUNCTION basht_is_owner(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION basht_is_owner(uuid) TO safwan_app;

-- The approved owner account itself (the same rule; NULL when there is none), for the ONE caller that has no account of its own:
-- the web notify loop reading the event feed (round-2 review I-A). Read-only and creates nothing, unlike auth_ensure_owner(), which
-- already hands the runtime role the same id after an owner login.
CREATE OR REPLACE FUNCTION basht_owner_account() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
  SELECT a.id FROM public.accounts a WHERE a.disabled_at IS NULL ORDER BY a.created_at, a.id LIMIT 1
$$;
REVOKE ALL ON FUNCTION basht_owner_account() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION basht_owner_account() TO safwan_app;

-- One row per conversation of an account. The engine key of a conversation is built from `id` alone (agent:main:app:owner:<id hex>),
-- which carries no account: `id` is therefore unique across ALL accounts, so one engine conversation has exactly one owner.
-- The legacy conversation is the one row with legacy = true and the fixed id 6c656761-6379-4000-8000-000000000000 ("legacy").
CREATE TABLE IF NOT EXISTS basht_threads (
  account_id       uuid NOT NULL CONSTRAINT basht_threads_account_fkey REFERENCES accounts(id) ON DELETE CASCADE,
  id               uuid NOT NULL,
  legacy           boolean NOT NULL DEFAULT false,
  title            text NOT NULL CONSTRAINT basht_threads_title_check
                     CHECK (char_length(title) BETWEEN 1 AND 80 AND title !~ '[[:cntrl:]]'),
  title_source     text NOT NULL DEFAULT 'default' CONSTRAINT basht_threads_title_source_check
                     CHECK (title_source IN ('auto', 'owner', 'default')),
  pinned_at        timestamptz,
  archived_at      timestamptz,
  hidden_at        timestamptz,
  last_activity_at timestamptz NOT NULL DEFAULT now(),
  last_read_at     timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  version          bigint NOT NULL DEFAULT 1 CONSTRAINT basht_threads_version_check CHECK (version > 0),
  CONSTRAINT basht_threads_pkey PRIMARY KEY (account_id, id),
  CONSTRAINT basht_threads_id_key UNIQUE (id),
  -- archive and hide clear the pin in the same UPDATE: a pinned conversation is always an active one
  CONSTRAINT basht_threads_pin_active CHECK (pinned_at IS NULL OR (archived_at IS NULL AND hidden_at IS NULL)),
  -- the existing conversation can be archived, never hidden ("deleted")
  CONSTRAINT basht_threads_legacy_not_hidden CHECK (NOT legacy OR hidden_at IS NULL),
  -- the legacy flag and the fixed legacy id go together: no other row can take that id, the legacy row no other id
  CONSTRAINT basht_threads_legacy_id CHECK (legacy = (id = '6c656761-6379-4000-8000-000000000000'::uuid))
);
CREATE UNIQUE INDEX IF NOT EXISTS basht_threads_single_legacy ON basht_threads ((true)) WHERE legacy;  -- global: one owner of the fixed key
CREATE INDEX IF NOT EXISTS basht_threads_active ON basht_threads (account_id, last_activity_at DESC, id)
  WHERE hidden_at IS NULL AND archived_at IS NULL AND pinned_at IS NULL;
CREATE INDEX IF NOT EXISTS basht_threads_pinned ON basht_threads (account_id, pinned_at) WHERE pinned_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS basht_threads_archived ON basht_threads (account_id, archived_at DESC, id) WHERE archived_at IS NOT NULL AND hidden_at IS NULL;
CREATE INDEX IF NOT EXISTS basht_threads_hidden ON basht_threads (account_id, hidden_at DESC, id) WHERE hidden_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS basht_threads_created ON basht_threads (account_id, created_at);
ALTER TABLE basht_threads ENABLE ROW LEVEL SECURITY;
ALTER TABLE basht_threads FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'basht_threads' AND policyname = 'basht_threads_owner') THEN
    CREATE POLICY basht_threads_owner ON basht_threads FOR ALL TO safwan_app
      USING (account_id = app_account_id()) WITH CHECK (account_id = app_account_id());
  END IF;
  -- RESTRICTIVE: ANDed with the policy above. A legacy row can only be INSERTED by the approved owner account (basht_is_owner).
  -- Together with the global single-legacy index, two accounts racing for it cannot both win, and a non-owner can never win.
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'basht_threads' AND policyname = 'basht_threads_legacy_owner') THEN
    CREATE POLICY basht_threads_legacy_owner ON basht_threads AS RESTRICTIVE FOR INSERT TO safwan_app
      WITH CHECK (NOT legacy OR (account_id = app_account_id() AND basht_is_owner(account_id)));
  END IF;
END $$;
GRANT SELECT, INSERT ON basht_threads TO safwan_app;  -- no DELETE: hide with restore, never a hard delete
GRANT UPDATE (title, title_source, pinned_at, archived_at, hidden_at, last_activity_at, last_read_at, version)
  ON basht_threads TO safwan_app;                     -- account_id, id, legacy and created_at are immutable for the runtime

-- At most 5 pinned conversations per account, the legacy one included when pinned. Enforced HERE (not only in the API) under a
-- per-account transaction lock, so two devices or two API workers pinning at once cannot exceed it. Runs as the caller, under RLS.
CREATE OR REPLACE FUNCTION basht_threads_pin_limit() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  pinned integer;
BEGIN
  IF NEW.pinned_at IS NOT NULL AND (TG_OP = 'INSERT' OR OLD.pinned_at IS NULL) THEN
    PERFORM pg_catalog.pg_advisory_xact_lock(7710071, pg_catalog.hashtext(NEW.account_id::text));
    SELECT pg_catalog.count(*) INTO pinned FROM public.basht_threads t
     WHERE t.account_id = NEW.account_id AND t.pinned_at IS NOT NULL AND t.id <> NEW.id;
    IF pinned >= 5 THEN
      RAISE EXCEPTION 'at most 5 pinned conversations' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_threads_pin_limit';
    END IF;
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION basht_threads_pin_limit() FROM PUBLIC;
CREATE OR REPLACE TRIGGER basht_threads_pin_limit
  BEFORE INSERT OR UPDATE OF pinned_at ON basht_threads
  FOR EACH ROW EXECUTE FUNCTION basht_threads_pin_limit();

-- At most 500 VISIBLE (not hidden) conversations per account, the legacy one not counted: enforced HERE too, for a create and for an
-- unhide alike, under the same per-account lock as the API's create (7710073), so neither path nor two workers can exceed it.
CREATE OR REPLACE FUNCTION basht_threads_visible_limit() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  visible integer;
BEGIN
  IF NOT NEW.legacy AND NEW.hidden_at IS NULL AND (TG_OP = 'INSERT' OR OLD.hidden_at IS NOT NULL) THEN
    PERFORM pg_catalog.pg_advisory_xact_lock(7710073, pg_catalog.hashtext(NEW.account_id::text));
    SELECT pg_catalog.count(*) INTO visible FROM public.basht_threads t
     WHERE t.account_id = NEW.account_id AND NOT t.legacy AND t.hidden_at IS NULL AND t.id <> NEW.id;
    IF visible >= 500 THEN
      RAISE EXCEPTION 'at most 500 visible conversations' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_threads_visible_limit';
    END IF;
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION basht_threads_visible_limit() FROM PUBLIC;
CREATE OR REPLACE TRIGGER basht_threads_visible_limit
  BEFORE INSERT OR UPDATE OF hidden_at ON basht_threads
  FOR EACH ROW EXECUTE FUNCTION basht_threads_visible_limit();

-- The durable record of every thread send (plan §4, the A1 state machine). The API is the only writer. `reserved` is committed in
-- its own transaction BEFORE the engine is called; the outcome is written in a second one. A client_msg_id is used once, ever:
-- unique per account (the primary key) AND across accounts (the engine's runId is the client_msg_id, global to the engine).
CREATE TABLE IF NOT EXISTS basht_sends (
  account_id    uuid NOT NULL CONSTRAINT basht_sends_account_fkey REFERENCES accounts(id) ON DELETE CASCADE,
  client_msg_id uuid NOT NULL,
  thread_id     uuid NOT NULL,
  state         text NOT NULL DEFAULT 'reserved' CONSTRAINT basht_sends_state_check
                  CHECK (state IN ('reserved', 'accepted', 'done', 'failed', 'stopped', 'interrupted', 'unknown', 'rejected', 'abandoned',
                                   'superseded')),
  body_sha256   bytea NOT NULL CONSTRAINT basht_sends_body_check CHECK (octet_length(body_sha256) = 32),  -- sha256(tid, text, image hashes); never the text
  run_id        text CONSTRAINT basht_sends_run_check CHECK (run_id IS NULL OR run_id = client_msg_id::text),
  engine_boot   text CONSTRAINT basht_sends_boot_check CHECK (engine_boot ~ '^[0-9a-f]{12}$'),
  refusal       text CONSTRAINT basht_sends_refusal_check CHECK (refusal ~ '^[a-z][a-z0-9_]{0,31}$'),
  engine_session_sha256 bytea CONSTRAINT basht_sends_session_check
                  CHECK (engine_session_sha256 IS NULL OR octet_length(engine_session_sha256) = 32),
  supersedes    uuid,          -- the refused send this one REPLACES (the owner's resend of a definite refusal is a new send, new id)
  -- the dispatch attempt of THIS id: 1 at the reservation, +1 for each same-id resend (of an unknown send). An outcome is written
  -- only for the attempt that produced it, so a late answer of an earlier call can never overwrite a newer reservation.
  attempt       integer NOT NULL DEFAULT 1 CONSTRAINT basht_sends_attempt_check CHECK (attempt BETWEEN 1 AND 1000),
  -- set when the engine says this unknown send can never be resent with its id (session_changed, window, …): final for the app
  resend_closed text CONSTRAINT basht_sends_resend_closed_check CHECK (resend_closed ~ '^[a-z][a-z0-9_]{0,31}$'),
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT basht_sends_pkey PRIMARY KEY (account_id, client_msg_id),
  CONSTRAINT basht_sends_client_msg_id_key UNIQUE (client_msg_id),
  -- composite: a send can only ever reference a conversation of ITS OWN account (FK checks run without RLS, so a key on the thread
  -- id alone would accept another account's thread). NO ACTION is checked at the end of the statement, so an account delete,
  -- which cascades into both tables in one statement, still goes through.
  CONSTRAINT basht_sends_thread_fkey FOREIGN KEY (account_id, thread_id) REFERENCES basht_threads (account_id, id) ON DELETE NO ACTION,
  CONSTRAINT basht_sends_supersedes_fkey FOREIGN KEY (account_id, supersedes) REFERENCES basht_sends (account_id, client_msg_id) ON DELETE NO ACTION,
  -- a run exists exactly when the engine accepted the send; an abandoned send keeps the run it had (abandoned from interrupted)
  -- or has none (abandoned from unknown / rejected). run_id and engine_boot always go together.
  CONSTRAINT basht_sends_run_state CHECK ((run_id IS NULL) = (engine_boot IS NULL) AND (state = 'abandoned'
    OR (state IN ('accepted', 'done', 'failed', 'stopped', 'interrupted')) = (run_id IS NOT NULL))),
  -- a refusal code exactly on a rejected send (and on the refused send a resend superseded)
  CONSTRAINT basht_sends_refusal_state CHECK ((state IN ('rejected', 'superseded')) = (refusal IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS basht_sends_run ON basht_sends (account_id, run_id) WHERE run_id IS NOT NULL;  -- run ownership
CREATE INDEX IF NOT EXISTS basht_sends_thread ON basht_sends (account_id, thread_id, created_at DESC);           -- FK + per-thread unknowns
CREATE UNIQUE INDEX IF NOT EXISTS basht_sends_successor ON basht_sends (account_id, supersedes) WHERE supersedes IS NOT NULL;  -- one successor
CREATE INDEX IF NOT EXISTS basht_sends_open ON basht_sends (account_id, updated_at) WHERE state IN ('reserved', 'unknown', 'interrupted');
ALTER TABLE basht_sends ENABLE ROW LEVEL SECURITY;
ALTER TABLE basht_sends FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'basht_sends' AND policyname = 'basht_sends_owner') THEN
    CREATE POLICY basht_sends_owner ON basht_sends FOR ALL TO safwan_app
      USING (account_id = app_account_id()) WITH CHECK (account_id = app_account_id());
  END IF;
END $$;
GRANT SELECT, INSERT ON basht_sends TO safwan_app;
GRANT UPDATE (state, run_id, engine_boot, refusal, engine_session_sha256, attempt, resend_closed, updated_at) ON basht_sends TO safwan_app;

-- The state machine, enforced by the database too (defence in depth behind app/basht_threads.py). Every role, the table owner
-- included, and EVERY column change (not only `state`). Allowed moves (plan §4, review I-1/I-2):
--   reserved    -> accepted | rejected | unknown
--   accepted    -> done | failed | stopped | interrupted
--   interrupted -> done | failed | stopped | abandoned      (a late terminal answer is recorded; nothing is re-sent)
--   unknown     -> accepted (read-only reconciliation) | reserved (the owner's same-id resend, attempt + 1) | abandoned
--   rejected    -> superseded (the owner's resend: a NEW send with a new id replaces it) | abandoned
--   done, failed, stopped, abandoned, superseded: final
-- A same-id resend only within 24 h and never once the engine closed it (resend_closed); a refused send is superseded only within
-- 24 h and never after a final refusal. The refusal code never changes on its own; `attempt` moves only with a resend;
-- `resend_closed` is set once and never cleared.
CREATE OR REPLACE FUNCTION basht_sends_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.state = OLD.state THEN
    IF NEW.refusal IS DISTINCT FROM OLD.refusal THEN
      RAISE EXCEPTION 'a refusal changes only with its state' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_sends_transition';
    END IF;
  ELSIF NOT ((OLD.state = 'reserved' AND NEW.state IN ('accepted', 'rejected', 'unknown'))
       OR (OLD.state = 'accepted' AND NEW.state IN ('done', 'failed', 'stopped', 'interrupted'))
       OR (OLD.state = 'interrupted' AND NEW.state IN ('done', 'failed', 'stopped', 'abandoned'))
       OR (OLD.state = 'unknown' AND NEW.state IN ('accepted', 'reserved', 'abandoned'))
       OR (OLD.state = 'rejected' AND NEW.state IN ('superseded', 'abandoned'))) THEN
    RAISE EXCEPTION 'send state % -> % is not allowed', OLD.state, NEW.state
      USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_sends_transition';
  END IF;
  IF NEW.state IS DISTINCT FROM OLD.state AND NEW.state IN ('reserved', 'superseded')
     AND (OLD.created_at <= pg_catalog.now() - interval '24 hours' OR OLD.resend_closed IS NOT NULL
          OR OLD.refusal IN ('conflict', 'command_not_allowed', 'bad_request', 'too_large')) THEN
    RAISE EXCEPTION 'this send may not be sent again' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_sends_transition';
  END IF;
  IF NEW.attempt <> OLD.attempt AND NOT (OLD.state = 'unknown' AND NEW.state = 'reserved' AND NEW.attempt = OLD.attempt + 1) THEN
    RAISE EXCEPTION 'the attempt moves only with a resend' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_sends_transition';
  END IF;
  IF OLD.resend_closed IS NOT NULL AND NEW.resend_closed IS DISTINCT FROM OLD.resend_closed THEN
    RAISE EXCEPTION 'a closed resend stays closed' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_sends_transition';
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION basht_sends_transition() FROM PUBLIC;
CREATE OR REPLACE TRIGGER basht_sends_transition
  BEFORE UPDATE ON basht_sends
  FOR EACH ROW EXECUTE FUNCTION basht_sends_transition();

-- A send that supersedes another is the owner's resend of a DEFINITE refusal: the replaced row must be this account's, of the
-- same conversation and body, already marked superseded (in the same transaction), and the successor keeps its created_at, so a
-- chain of resends never extends the 24 h window of the original message (round-2 review M-a). Runs as the caller, under RLS.
CREATE OR REPLACE FUNCTION basht_sends_successor() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.supersedes IS NOT NULL AND NOT EXISTS (
       SELECT 1 FROM public.basht_sends o WHERE o.account_id = NEW.account_id AND o.client_msg_id = NEW.supersedes
          AND o.state = 'superseded' AND o.thread_id = NEW.thread_id AND o.body_sha256 = NEW.body_sha256
          AND o.created_at = NEW.created_at) THEN
    RAISE EXCEPTION 'a successor needs its superseded send' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_sends_successor';
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION basht_sends_successor() FROM PUBLIC;
CREATE OR REPLACE TRIGGER basht_sends_successor
  BEFORE INSERT ON basht_sends
  FOR EACH ROW EXECUTE FUNCTION basht_sends_successor();

-- A table that already existed under one of these names must have exactly this shape; otherwise refuse (and roll everything back).
DO $$
DECLARE
  shape text;
BEGIN
  SELECT string_agg(c.relname || '.' || a.attname || ':' || format_type(a.atttypid, a.atttypmod) || CASE WHEN a.attnotnull THEN '!' ELSE '' END, ',' ORDER BY c.relname, a.attnum)
    INTO shape
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
   WHERE c.relnamespace = 'public'::regnamespace AND c.relname IN ('basht_threads', 'basht_sends') AND a.attnum > 0 AND NOT a.attisdropped;
  IF shape IS DISTINCT FROM
     'basht_sends.account_id:uuid!,basht_sends.client_msg_id:uuid!,basht_sends.thread_id:uuid!,basht_sends.state:text!,'
     'basht_sends.body_sha256:bytea!,basht_sends.run_id:text,basht_sends.engine_boot:text,basht_sends.refusal:text,'
     'basht_sends.engine_session_sha256:bytea,basht_sends.supersedes:uuid,basht_sends.attempt:integer!,basht_sends.resend_closed:text,'
     'basht_sends.created_at:timestamp with time zone!,'
     'basht_sends.updated_at:timestamp with time zone!,'
     'basht_threads.account_id:uuid!,basht_threads.id:uuid!,basht_threads.legacy:boolean!,basht_threads.title:text!,'
     'basht_threads.title_source:text!,basht_threads.pinned_at:timestamp with time zone,basht_threads.archived_at:timestamp with time zone,'
     'basht_threads.hidden_at:timestamp with time zone,basht_threads.last_activity_at:timestamp with time zone!,'
     'basht_threads.last_read_at:timestamp with time zone,basht_threads.created_at:timestamp with time zone!,basht_threads.version:bigint!' THEN
    RAISE EXCEPTION 'basht_threads / basht_sends exist with an unexpected shape: refusing';
  END IF;
  IF (SELECT count(*) FROM pg_constraint WHERE conrelid IN ('public.basht_threads'::regclass, 'public.basht_sends'::regclass) AND conname IN (
        'basht_threads_account_fkey', 'basht_threads_title_check', 'basht_threads_title_source_check', 'basht_threads_version_check',
        'basht_threads_pkey', 'basht_threads_id_key', 'basht_threads_pin_active', 'basht_threads_legacy_not_hidden', 'basht_threads_legacy_id',
        'basht_sends_account_fkey', 'basht_sends_state_check', 'basht_sends_body_check', 'basht_sends_run_check', 'basht_sends_boot_check',
        'basht_sends_refusal_check', 'basht_sends_session_check', 'basht_sends_pkey', 'basht_sends_client_msg_id_key',
        'basht_sends_thread_fkey', 'basht_sends_supersedes_fkey', 'basht_sends_run_state', 'basht_sends_refusal_state',
        'basht_sends_attempt_check', 'basht_sends_resend_closed_check')) <> 24 THEN
    RAISE EXCEPTION 'basht_threads / basht_sends exist without their constraints: refusing';
  END IF;
  -- and their indexes (the unique ones by uniqueness too: one legacy row, one successor per send)
  IF (SELECT count(*) FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid
       WHERE i.indrelid IN ('public.basht_threads'::regclass, 'public.basht_sends'::regclass)
         AND (x.relname, i.indisunique) IN (('basht_threads_pkey', true), ('basht_threads_id_key', true), ('basht_threads_single_legacy', true),
              ('basht_threads_active', false), ('basht_threads_pinned', false), ('basht_threads_archived', false), ('basht_threads_hidden', false),
              ('basht_threads_created', false), ('basht_sends_pkey', true), ('basht_sends_client_msg_id_key', true), ('basht_sends_run', true),
              ('basht_sends_successor', true), ('basht_sends_thread', false), ('basht_sends_open', false))) <> 14 THEN
    RAISE EXCEPTION 'basht_threads / basht_sends exist without their indexes: refusing';
  END IF;
END $$;
