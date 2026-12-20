"""The parts of the recovery runbook that restate something the schema already decides.

Issue #213. `docs/recovery.md` is read during an incident by somebody who did not write the code,
so the two places where it restates the schema are checked against the schema rather than trusted.

Every table needs a row saying what it holds and how to get it back. A table added without one is a
table nobody has decided how to recover, and the person who finds that out is the one restoring it.

Every enum column needs its check. Those columns are plain text with no constraint, and one value
the code does not know makes every read of the table fail. The runbook lists the values the code
knows, so a value added to an enum and not to the list would send an operator after a corruption
that is not there.
"""

from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import Enum

from shannon.db import models  # noqa: F401  (registers every table on the metadata below)
from shannon.db.base import Base

ROOT = Path(__file__).parents[2]
RUNBOOK = (ROOT / "docs" / "recovery.md").read_text(encoding="utf-8")


def test_every_table_has_a_recovery_row() -> None:
    """A row is a table line that starts with the table's name in backticks."""
    documented = set(re.findall(r"^\| `(\w+)` \|", RUNBOOK, re.M))
    missing = set(Base.metadata.tables) - documented

    assert not missing, f"tables with no row in docs/recovery.md section 4: {sorted(missing)}"


def test_every_enum_column_has_its_check() -> None:
    """The check must be in a statement that reads the column's own table.

    Matched within one statement, from `FROM <table>` to the next semicolon, and on the whole
    column name: `object_type` is the end of `github_object_type`, and both list the same values,
    so a plain substring would let one table's check stand in for the other's.

    The values are compared in the enum's own order, so the check reads like the code.
    """
    missing = []
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if not isinstance(column.type, Enum):
                continue
            values = ", ".join(f"'{value}'" for value in column.type.enums)
            check = rf"FROM {table.name}\b[^;]*?(?<!\w){column.name} NOT IN \({re.escape(values)}\)"
            if not re.search(check, RUNBOOK):
                missing.append(f"{table.name}.{column.name} NOT IN ({values})")

    assert not missing, f"docs/recovery.md section 9 lacks or misstates: {missing}"
