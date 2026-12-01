"""The migration ledger guard (docs/MIGRATIONS.md). No database needed: it reads the migration files and the ledger table.

It exists so two parallel tracks cannot both add the same migration number, and so a number is never skipped silently.
`ledger_problems()` is a pure function so the rules themselves are tested against synthetic directories below.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.db.migrate import MIGRATIONS_DIR, discover

LEDGER = Path(__file__).resolve().parents[3] / "docs" / "MIGRATIONS.md"
FILE_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
ROW = re.compile(r"^\|\s*(\d{4})\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|\s*$")
STATUSES = {"applied", "reserved"}


SEPARATE = re.compile(r"^## Separate tracks", re.M)


def main_track(ledger_text: str) -> str:
    """The part of the ledger that describes services/api/migrations/: everything before the "Separate tracks (not checked)" section
    (tracks with their own folder and numbering, e.g. migrations_hq/, are listed there and never validated)."""
    m = SEPARATE.search(ledger_text)
    return ledger_text[: m.start()] if m else ledger_text


def ledger_problems(files: list[str], ledger_text: str) -> list[str]:
    ledger_text = main_track(ledger_text)
    problems: list[str] = []
    numbers: dict[str, str] = {}
    for name in files:
        m = FILE_NAME.match(name)
        if not m:
            problems.append(f"migration file name does not match ^\\d{{4}}_[a-z0-9_]+\\.sql$: {name}")
            continue
        if m.group(1) in numbers:
            problems.append(f"duplicate migration number {m.group(1)}: {numbers[m.group(1)]} and {name}")
            continue
        numbers[m.group(1)] = name

    rows: dict[str, tuple[str, str]] = {}
    for line in ledger_text.splitlines():
        m = ROW.match(line)
        if not m:
            continue
        number, file, _owner, _purpose, status = m.groups()
        if number in rows:
            problems.append(f"ledger lists number {number} twice")
            continue
        if status not in STATUSES:
            problems.append(f"ledger row {number}: status must be one of {sorted(STATUSES)}, got {status!r}")
        rows[number] = (file, status)

    for number, name in numbers.items():
        if number not in rows:
            problems.append(f"{name} has no row in docs/MIGRATIONS.md (claim the number in the ledger in the same PR)")
    for number, (file, status) in rows.items():
        if status == "applied":
            if number not in numbers:
                problems.append(f"ledger row {number} is 'applied' but no migration file has that number")
            elif numbers[number] != file:
                problems.append(f"ledger row {number} names {file} but the file is {numbers[number]}")
        elif status == "reserved" and number in numbers:
            problems.append(f"ledger row {number} is 'reserved' but {numbers[number]} exists: mark it 'applied'")
    if numbers:
        for n in range(1, int(max(numbers)) + 1):
            key = f"{n:04d}"
            if key not in numbers and key not in rows:
                problems.append(f"gap: no migration file and no ledger row for {key}")
    return problems


def test_real_migrations_match_the_ledger():
    assert LEDGER.is_file(), "docs/MIGRATIONS.md is missing"
    files = sorted(p.name for p in MIGRATIONS_DIR.iterdir() if p.is_file())
    assert ledger_problems(files, LEDGER.read_text(encoding="utf-8")) == []


def test_the_ledger_has_a_separate_tracks_section_that_is_not_checked():
    text = LEDGER.read_text(encoding="utf-8")
    assert SEPARATE.search(text) and "migrations_hq" in text[SEPARATE.search(text).start():]


def test_rows_of_separate_tracks_are_not_validated():
    ledger = (GOOD + "\n## Separate tracks (not checked)\n\n| 0001 | 0001_hq.sql | HQ | own schema | applied |\n| 0042 | 0042_hq.sql | HQ | x | applied |\n"
              "| 0003 | whatever | HQ | duplicate of a main number | bogus |\n")
    assert ledger_problems(["0001_a.sql", "0002_b.sql"], ledger) == []
    assert "twice" not in " ".join(ledger_problems(["0001_a.sql", "0002_b.sql"], ledger))


def test_a_main_track_row_above_the_separate_section_is_still_checked():
    ledger = GOOD + "| 0009 | 0009_x.sql | y | z | applied |\n## Separate tracks (not checked)\n"
    assert any("'applied' but no migration file" in p for p in ledger_problems(["0001_a.sql", "0002_b.sql"], ledger))


def test_files_in_a_subfolder_are_not_main_track_migrations(tmp_path: Path):
    (tmp_path / "0001_a.sql").write_text("SELECT 1;")
    (tmp_path / "migrations_hq").mkdir()
    (tmp_path / "migrations_hq" / "0001_hq.sql").write_text("SELECT 1;")
    (tmp_path / "migrations_hq" / "0007_hq.sql").write_text("SELECT 1;")
    assert [m.version for m in discover(tmp_path)] == ["0001"]  # the runner's contiguity check sees one folder only


def test_the_ledger_records_0008_for_b6():
    rows = [ln for ln in LEDGER.read_text(encoding="utf-8").splitlines() if ln.startswith("| 0008 ")]
    assert len(rows) == 1 and "0008_basht_thread_reads.sql" in rows[0]


def test_the_ledger_records_0009_for_b7():
    rows = [ln for ln in LEDGER.read_text(encoding="utf-8").splitlines() if ln.startswith("| 0009 ")]
    assert len(rows) == 1 and "0009_basht_files.sql" in rows[0] and rows[0].rstrip().endswith("| applied |")


GOOD = (
    "| 0001 | 0001_a.sql | x | y | applied |\n"
    "| 0002 | 0002_b.sql | x | y | applied |\n"
    "| 0003 | 0003_c.sql | x | y | reserved |\n"
)


def test_a_consistent_ledger_passes():
    assert ledger_problems(["0001_a.sql", "0002_b.sql"], GOOD) == []


@pytest.mark.parametrize("name", ["1_a.sql", "0001-a.sql", "0001_A.sql", "0001_a.SQL", "0001_a b.sql", "00001_a.sql", "0001_.sql", "0001.sql"])
def test_a_bad_file_name_fails(name: str):
    assert any("does not match" in p for p in ledger_problems(["0001_a.sql", name], GOOD))


def test_a_duplicate_number_fails():
    problems = ledger_problems(["0001_a.sql", "0002_b.sql", "0002_other.sql"], GOOD)
    assert any("duplicate migration number 0002" in p for p in problems)


def test_a_gap_not_in_the_ledger_fails():
    ledger = "| 0001 | 0001_a.sql | x | y | applied |\n| 0003 | 0003_c.sql | x | y | applied |\n"
    problems = ledger_problems(["0001_a.sql", "0003_c.sql"], ledger)
    assert any("gap" in p and "0002" in p for p in problems)


def test_a_gap_recorded_as_reserved_passes():
    ledger = (
        "| 0001 | 0001_a.sql | x | y | applied |\n"
        "| 0002 | 0002_b.sql | x | y | reserved |\n"
        "| 0003 | 0003_c.sql | x | y | applied |\n"
    )
    assert ledger_problems(["0001_a.sql", "0003_c.sql"], ledger) == []


def test_an_applied_row_without_a_file_fails():
    assert any("'applied' but no migration file" in p for p in ledger_problems(["0001_a.sql"], GOOD))


def test_an_applied_row_naming_another_file_fails():
    assert any("names 0002_b.sql but the file is" in p for p in ledger_problems(["0001_a.sql", "0002_other.sql"], GOOD))


def test_a_file_without_a_row_fails():
    assert any("has no row" in p for p in ledger_problems(["0001_a.sql", "0002_b.sql", "0003_c.sql", "0004_d.sql"], GOOD))


def test_a_reserved_row_whose_file_exists_fails():
    assert any("'reserved' but 0003_c.sql exists" in p for p in ledger_problems(["0001_a.sql", "0002_b.sql", "0003_c.sql"], GOOD))


def test_a_number_listed_twice_or_an_unknown_status_fails():
    assert any("twice" in p for p in ledger_problems([], GOOD + "| 0001 | 0001_a.sql | x | y | applied |\n"))
    assert any("status must be" in p for p in ledger_problems([], "| 0001 | 0001_a.sql | x | y | done |\n"))
