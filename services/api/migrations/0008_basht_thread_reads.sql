-- 0008_basht_thread_reads (BASHT batch 6, B6-2): the owner's read state per conversation, so "unread" is the same on every device.
-- Additive only (expand step of expand/contract): ONE new table, its policy, grant and two triggers. No existing table, column,
-- policy, grant or function is changed, and no row of an existing table is written.
-- Nothing here is used until the API's BASHT_READ_STATE flag is on (with BASHT_THREADS): with it off the API never reads this table.
-- (basht_threads.last_read_at, 0007, stays as it is; the API counts a conversation as read up to the later of the two.)
--
-- Locks: the new table references `accounts` and `basht_threads`, so creating it takes a brief SHARE ROW EXCLUSIVE lock on each (it
-- blocks their INSERT/UPDATE/DELETE, never reads, for the length of this transaction: milliseconds). lock_timeout makes the migration
-- FAIL instead of queueing behind a long transaction (and making every later conversation write queue behind it). Re-running it takes
-- no lock on any PRE-EXISTING table (every step is IF NOT EXISTS / OR REPLACE / guarded); it does take brief locks on its own table
-- (ALTER TABLE … ENABLE/FORCE ROW LEVEL SECURITY and CREATE OR REPLACE TRIGGER lock basht_thread_reads).
--
-- Idempotent: the runner applies it once (checksum, schema_migrations). Run again by hand, every statement changes nothing, and the last
-- block refuses (rolling the whole file back) if a table of the same name exists with a different shape.
SET LOCAL lock_timeout = '5s';

-- One row per conversation that was ever read: when the owner last read it. The composite key (account_id, thread_id) -> basht_threads
-- (account_id, id) makes a row of one account unable to point at a conversation of another (FK checks run without RLS, so a key on
-- the thread id alone would accept it). Deleting a conversation row (never done by the runtime: it has no DELETE) or the account
-- removes its read row with it.
CREATE TABLE IF NOT EXISTS basht_thread_reads (
  account_id   uuid NOT NULL CONSTRAINT basht_thread_reads_account_fkey REFERENCES accounts(id) ON DELETE CASCADE,
  thread_id    uuid NOT NULL,
  last_read_at timestamptz NOT NULL,
  updated_at   timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT basht_thread_reads_pkey PRIMARY KEY (thread_id),
  CONSTRAINT basht_thread_reads_thread_fkey FOREIGN KEY (account_id, thread_id) REFERENCES basht_threads (account_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS basht_thread_reads_account ON basht_thread_reads (account_id);  -- the account's rows (list) and the account cascade
ALTER TABLE basht_thread_reads ENABLE ROW LEVEL SECURITY;
ALTER TABLE basht_thread_reads FORCE ROW LEVEL SECURITY;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'basht_thread_reads' AND policyname = 'basht_thread_reads_owner') THEN
    CREATE POLICY basht_thread_reads_owner ON basht_thread_reads FOR ALL TO safwan_app
      USING (account_id = app_account_id()) WITH CHECK (account_id = app_account_id());
  END IF;
END $$;
GRANT SELECT, INSERT ON basht_thread_reads TO safwan_app;  -- no DELETE: a read mark is never removed
GRANT UPDATE (last_read_at, updated_at) ON basht_thread_reads TO safwan_app;  -- account_id and thread_id are immutable for the runtime

-- Reads only move FORWARD (plan B6 §2: "never back", GREATEST), enforced HERE so that no writer, whichever statement it uses, can
-- move a conversation back to unread: an update with an older time keeps the stored one (and leaves updated_at alone). A read can
-- never claim the future either (beyond one minute of clock difference): the API clamps to the database's own clock.
-- Runs as the caller; touches only the row being written.
CREATE OR REPLACE FUNCTION basht_thread_reads_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.last_read_at > pg_catalog.clock_timestamp() + interval '1 minute' THEN
    RAISE EXCEPTION 'a read mark cannot be in the future' USING ERRCODE = 'check_violation', CONSTRAINT = 'basht_thread_reads_future';
  END IF;
  IF TG_OP = 'UPDATE' THEN
    IF NEW.last_read_at > OLD.last_read_at THEN
      NEW.updated_at := pg_catalog.now();
    ELSE
      NEW.last_read_at := OLD.last_read_at;
      NEW.updated_at := OLD.updated_at;
    END IF;
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION basht_thread_reads_guard() FROM PUBLIC;
CREATE OR REPLACE TRIGGER basht_thread_reads_guard
  BEFORE INSERT OR UPDATE ON basht_thread_reads
  FOR EACH ROW EXECUTE FUNCTION basht_thread_reads_guard();

-- A table that already existed under this name must have exactly this shape; otherwise refuse (and roll everything back).
DO $$
DECLARE
  shape text;
BEGIN
  SELECT string_agg(c.relname || '.' || a.attname || ':' || format_type(a.atttypid, a.atttypmod) || CASE WHEN a.attnotnull THEN '!' ELSE '' END, ',' ORDER BY a.attnum)
    INTO shape
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
   WHERE c.relnamespace = 'public'::regnamespace AND c.relname = 'basht_thread_reads' AND a.attnum > 0 AND NOT a.attisdropped;
  IF shape IS DISTINCT FROM
     'basht_thread_reads.account_id:uuid!,basht_thread_reads.thread_id:uuid!,basht_thread_reads.last_read_at:timestamp with time zone!,'
     'basht_thread_reads.updated_at:timestamp with time zone!' THEN
    RAISE EXCEPTION 'basht_thread_reads exists with an unexpected shape: refusing';
  END IF;
  IF (SELECT count(*) FROM pg_constraint WHERE conrelid = 'public.basht_thread_reads'::regclass
        AND conname IN ('basht_thread_reads_account_fkey', 'basht_thread_reads_pkey', 'basht_thread_reads_thread_fkey')) <> 3 THEN
    RAISE EXCEPTION 'basht_thread_reads exists without its constraints: refusing';
  END IF;
  IF (SELECT count(*) FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid
       WHERE i.indrelid = 'public.basht_thread_reads'::regclass
         AND (x.relname, i.indisunique) IN (('basht_thread_reads_pkey', true), ('basht_thread_reads_account', false))) <> 2 THEN
    RAISE EXCEPTION 'basht_thread_reads exists without its indexes: refusing';
  END IF;
END $$;
