# Migration ledger

Every SQL migration of the API (`services/api/migrations/NNNN_name.sql`) has exactly one row here. The number is the order
the runner (`app/db/migrate.py`) applies them in: contiguous from `0001`, no duplicates, no edits to an applied file.

**Rule:** a new track claims the next free number (`0010` and up) by editing this ledger **in the same pull request** that adds the
file. Two tracks must never both add the same number: the second one to merge renumbers, and says so in its own PR.
A number can be **reserved** here ahead of its file (status `reserved`) so a parallel track does not take it; the row is flipped to
`applied` by the pull request that adds the file.

`services/api/tests/test_migration_ledger.py` enforces this in CI (no database needed). It fails on: a duplicate numeric prefix, a
file whose name does not match `^\d{4}_[a-z0-9_]+\.sql$`, a file with no row here, a gap between files that is not recorded here, a
row marked `applied` whose file does not exist (or has another name), and a row marked `reserved` whose file already exists.

Statuses: `applied` (the file is in the repository), `reserved` (the number is taken, the file is not written yet).
Keep each row on one line: the test reads the table. Only the table under "Main track" is checked, against `services/api/migrations/`
(the runner's `discover()` reads that one folder and nothing below or beside it).

## Main track (`services/api/migrations/`, checked by CI)

| Number | File | Owner / track | Purpose | Status |
| --- | --- | --- | --- | --- |
| 0001 | 0001_core.sql | B1 platform | Runtime role `safwan_app`, accounts, sessions, service-to-service nonce store | applied |
| 0002 | 0002_tenant_data.sql | B1 platform | First account-owned tables (`sync_records`, `audit_log`) under FORCE row level security | applied |
| 0003 | 0003_hardening.sql | B1 platform | Findings of the second B1 security review | applied |
| 0004 | 0004_ai_chat.sql | Chat AI | Durable Claude chat controls (conversations and messages on `sync_records`) | applied |
| 0005 | 0005_owner_auth.sql | Owner auth (A1) | One owner session opened by owner code or passkey | applied |
| 0006 | 0006_session_devices.sql | Login gate | Owner-visible device name on a session | applied |
| 0007 | 0007_basht_threads.sql | BASHT B4 | Independent conversations (`basht_threads`) and the durable record of every thread send (`basht_sends`) | applied |
| 0008 | 0008_basht_thread_reads.sql | BASHT B6 | BASHT read state: `basht_thread_reads` (per-conversation last-read time, never moves backwards) | applied |
| 0009 | 0009_basht_files.sql | BASHT B7 | BASHT documents: `basht_files` (original names, kinds, sizes, hashes and states of the owner's files; bytes stay on the engine) | applied |

## Separate tracks (not checked)

Tracks that keep their migrations outside `services/api/migrations/` have their own numbering and are **not** validated by
`test_migration_ledger.py`: a row below may say `applied` without a file in `migrations/`, and its numbers do not take main-track numbers.
They are listed here only so nobody mistakes them for a gap.

| Folder | Track | Schema / numbering | Notes |
| --- | --- | --- | --- |
| `services/api/migrations_hq/` | HQ (agents foundation) | own schema `hq`, own sequence | Not applied by `app/db/migrate.py`; rows of this track are not validated |
