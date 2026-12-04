-- 0009_basht_files (BASHT batch 7): the owner's documents. One row per file the owner sent BASHT (direction 'in') or, later, BASHT
-- sent back ('out', B7 [L7]): its ORIGINAL name (which lives here only: the engine sees doc-<n>.<ext> and an opaque id), what the engine
-- detected (kind, mime, size, sha256), where it went (thread, send, position n) and its state.
-- Additive only (expand step of expand/contract): ONE new table, its policy, grants and one trigger. No existing table, column, policy,
-- grant or function is changed, and no row of an existing table is written. No bytes and no engine path are ever stored here.
-- Nothing here is used until the API's BASHT_FILES flag is on (with BASHT_THREADS): with it off the API never reads or writes this table.
--
-- Locks: the new table references `accounts`, `basht_threads` and `basht_sends`, so creating it takes a brief SHARE ROW EXCLUSIVE lock
-- on each (it blocks their INSERT/UPDATE/DELETE, never reads, for the length of this transaction: milliseconds). lock_timeout makes the
-- migration FAIL instead of queueing behind a long transaction (and making every later conversation write queue behind it). Re-running
-- it takes no lock on any PRE-EXISTING table (every step is IF NOT EXISTS / OR REPLACE / guarded); it does take brief locks on its own
-- table (ALTER TABLE … ENABLE/FORCE ROW LEVEL SECURITY and CREATE OR REPLACE TRIGGER lock basht_files).
--
-- Idempotent: the runner applies it once (checksum, schema_migrations). Run again by hand, every statement changes nothing, and the last
-- block refuses (rolling the whole file back) if a table of the same name exists with a different shape.
SET LOCAL lock_timeout = '5s';

-- `id` is the API's id (what the app sees; derived from the upload's Idempotency-Key, so a retried upload is the same row).
-- `engine_id` is the engine's (32 hex), unique per account. The composite keys (account_id, thread_id) -> basht_threads and
-- (account_id, client_msg_id) -> basht_sends make a row of one account unable to point at another account's conversation or send
-- (FK checks run without RLS, so a key on the bare id would accept it). NO ACTION is checked at the end of the statement, so an
-- account delete, which cascades into all three tables in one statement, still goes through.
CREATE TABLE IF NOT EXISTS basht_files (
  id            uuid NOT NULL,
  account_id    uuid NOT NULL CONSTRAINT basht_files_account_fkey REFERENCES accounts(id) ON DELETE CASCADE,
  engine_id     text NOT NULL CONSTRAINT basht_files_engine_id_check CHECK (engine_id ~ '^[0-9a-f]{32}$'),
  thread_id     uuid,
  client_msg_id uuid,
  n             smallint CONSTRAINT basht_files_n_check CHECK (n BETWEEN 1 AND 3),
  direction     text NOT NULL CONSTRAINT basht_files_direction_check CHECK (direction IN ('in', 'out')),
  -- the original name (the API cleans it: no controls, no path, at most 255 bytes of UTF-8)
  name          text NOT NULL CONSTRAINT basht_files_name_check
                  CHECK (char_length(name) >= 1 AND octet_length(name) <= 255 AND name !~ '[[:cntrl:]/\\]'),
  kind          text NOT NULL CONSTRAINT basht_files_kind_check CHECK (kind ~ '^[a-z0-9]{1,16}$'),
  mime          text NOT NULL CONSTRAINT basht_files_mime_check CHECK (mime ~ '^[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,127}$'),
  size          bigint NOT NULL CONSTRAINT basht_files_size_check CHECK (size BETWEEN 0 AND 1073741824),
  sha256        text NOT NULL CONSTRAINT basht_files_sha256_check CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  state         text NOT NULL DEFAULT 'staged' CONSTRAINT basht_files_state_check CHECK (state IN ('staged', 'sent', 'failed', 'deleted')),
  -- what the extraction read (pages, chars, warnings…: counts and closed codes, never text), small by construction
  extract       jsonb CONSTRAINT basht_files_extract_check
                  CHECK (extract IS NULL OR (jsonb_typeof(extract) = 'object' AND octet_length(extract::text) <= 8192)),
  created_at    timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz,
  deleted_at    timestamptz,
  CONSTRAINT basht_files_pkey PRIMARY KEY (id),
  CONSTRAINT basht_files_engine_key UNIQUE (account_id, engine_id),
  CONSTRAINT basht_files_thread_fkey FOREIGN KEY (account_id, thread_id) REFERENCES basht_threads (account_id, id) ON DELETE NO ACTION,
  CONSTRAINT basht_files_send_fkey FOREIGN KEY (account_id, client_msg_id) REFERENCES basht_sends (account_id, client_msg_id) ON DELETE NO ACTION,
  -- a deleted file says when; nothing else carries deleted_at
  CONSTRAINT basht_files_deleted_state CHECK ((state = 'deleted') = (deleted_at IS NOT NULL)),
  -- a position exactly with a send, a send only inside a conversation; a sent file always has all three
  CONSTRAINT basht_files_binding CHECK ((client_msg_id IS NULL) = (n IS NULL) AND (client_msg_id IS NULL OR thread_id IS NOT NULL)
                                        AND (state <> 'sent' OR client_msg_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS basht_files_recent ON basht_files (account_id, created_at DESC, id DESC);   -- the library, newest first; the day's quota
CREATE INDEX IF NOT EXISTS basht_files_thread ON basht_files (account_id, thread_id) WHERE thread_id IS NOT NULL;  -- per conversation; FK
-- one file per (send, position): history maps doc-<n>.<ext> of a send back to exactly one original name
CREATE UNIQUE INDEX IF NOT EXISTS basht_files_message ON basht_files (account_id, client_msg_id, n) WHERE client_msg_id IS NOT NULL;
ALTER TABLE basht_files ENABLE ROW LEVEL SECURITY;
ALTER TABLE basht_files FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'basht_files' AND policyname = 'basht_files_owner') THEN
    CREATE POLICY basht_files_owner ON basht_files FOR ALL TO safwan_app
      USING (account_id = app_account_id()) WITH CHECK (account_id = app_account_id());
  END IF;
END $$;
GRANT SELECT, INSERT ON basht_files TO safwan_app;  -- no DELETE: a file is marked deleted (and its bytes removed by the engine), never erased here
GRANT UPDATE (state, thread_id, client_msg_id, n, extract, deleted_at, expires_at) ON basht_files TO safwan_app;
                                                    -- id, account, engine id, direction, name, kind, mime, size, sha256, created_at: immutable

-- The state machine, enforced by the database too (defence in depth behind app/basht_files.py). Every role, the table owner included:
--   staged  -> sent (bound to a send) | deleted | failed
--   sent    -> staged (that send was DEFINITELY refused: nothing reached the gateway) | deleted | failed
--   failed  -> deleted
--   deleted: final (deleted_at never changes once set)
-- A deleted file is never bound to a send again, and a binding only changes with a move to `sent`.
CREATE OR REPLACE FUNCTION basht_files_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.state IS DISTINCT FROM OLD.state AND NOT (
       (OLD.state = 'staged' AND NEW.state IN ('sent', 'deleted', 'failed'))
    OR (OLD.state = 'sent' AND NEW.state IN ('staged', 'deleted', 'failed'))
    OR (OLD.state = 'failed' AND NEW.state = 'deleted')) THEN
    RAISE EXCEPTION 'file state % -> % is not allowed', OLD.state, NEW.state
      USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_files_transition';
  END IF;
  IF OLD.state = 'deleted' AND (NEW.deleted_at IS DISTINCT FROM OLD.deleted_at OR NEW.extract IS DISTINCT FROM OLD.extract
                                OR NEW.expires_at IS DISTINCT FROM OLD.expires_at) THEN
    RAISE EXCEPTION 'a deleted file does not change' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_files_transition';
  END IF;
  IF (NEW.thread_id, NEW.client_msg_id, NEW.n) IS DISTINCT FROM (OLD.thread_id, OLD.client_msg_id, OLD.n) AND NEW.state <> 'sent' THEN
    RAISE EXCEPTION 'a file is bound to a send only as it is sent' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_files_transition';
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION basht_files_transition() FROM PUBLIC;
CREATE OR REPLACE TRIGGER basht_files_transition
  BEFORE UPDATE ON basht_files
  FOR EACH ROW EXECUTE FUNCTION basht_files_transition();

-- A table that already existed under this name must have exactly this shape; otherwise refuse (and roll everything back).
DO $$
DECLARE
  shape text;
BEGIN
  SELECT string_agg(c.relname || '.' || a.attname || ':' || format_type(a.atttypid, a.atttypmod) || CASE WHEN a.attnotnull THEN '!' ELSE '' END, ',' ORDER BY a.attnum)
    INTO shape
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
   WHERE c.relnamespace = 'public'::regnamespace AND c.relname = 'basht_files' AND a.attnum > 0 AND NOT a.attisdropped;
  IF shape IS DISTINCT FROM
     'basht_files.id:uuid!,basht_files.account_id:uuid!,basht_files.engine_id:text!,basht_files.thread_id:uuid,'
     'basht_files.client_msg_id:uuid,basht_files.n:smallint,basht_files.direction:text!,basht_files.name:text!,basht_files.kind:text!,'
     'basht_files.mime:text!,basht_files.size:bigint!,basht_files.sha256:text!,basht_files.state:text!,basht_files.extract:jsonb,'
     'basht_files.created_at:timestamp with time zone!,basht_files.expires_at:timestamp with time zone,'
     'basht_files.deleted_at:timestamp with time zone' THEN
    RAISE EXCEPTION 'basht_files exists with an unexpected shape: refusing';
  END IF;
  IF (SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.basht_files'::regclass AND conname IN (
        'basht_files_account_fkey', 'basht_files_engine_id_check', 'basht_files_n_check', 'basht_files_direction_check',
        'basht_files_name_check', 'basht_files_kind_check', 'basht_files_mime_check', 'basht_files_size_check', 'basht_files_sha256_check',
        'basht_files_state_check', 'basht_files_extract_check', 'basht_files_pkey', 'basht_files_engine_key', 'basht_files_thread_fkey',
        'basht_files_send_fkey', 'basht_files_deleted_state', 'basht_files_binding')) <> 17 THEN
    RAISE EXCEPTION 'basht_files exists without its constraints: refusing';
  END IF;
  IF (SELECT count(*) FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid
       WHERE i.indrelid = 'public.basht_files'::regclass
         AND (x.relname, i.indisunique) IN (('basht_files_pkey', true), ('basht_files_engine_key', true), ('basht_files_message', true),
              ('basht_files_recent', false), ('basht_files_thread', false))) <> 5 THEN
    RAISE EXCEPTION 'basht_files exists without its indexes: refusing';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid = 'public.basht_files'::regclass AND relrowsecurity AND relforcerowsecurity) THEN
    RAISE EXCEPTION 'basht_files exists without forced row level security: refusing';
  END IF;
END $$;
