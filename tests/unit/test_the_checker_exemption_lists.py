"""Neither type checker has a list of files it skips.

There were two: mypy's `ignore_errors` overrides and pyright's `ignore`, which let both checkers
gate the tree before the tests were clean. The tests were fixed a folder at a time (#205), the
two lists were held to each other while they lasted (#206), and the command tests, the last on
them, left once the commands stopped handing their helpers a `discord.Interaction` (#207).

The lists were a ratchet, and a ratchet only turns one way. A file that fails a checker now is
fixed, not listed; anybody who really needs a list back has to delete this test to add one, and
that is a decision a reviewer will see.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parents[2]


def config() -> dict[str, Any]:
    with (ROOT / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)


def test_mypy_skips_no_module() -> None:
    overrides = config()["tool"]["mypy"].get("overrides", [])
    skipped = [override["module"] for override in overrides if override.get("ignore_errors")]

    assert not skipped, f"mypy skips {skipped}. Fix them for mypy rather than listing them"


def test_pyright_ignores_no_file() -> None:
    ignored = config()["tool"]["pyright"].get("ignore", [])

    assert not ignored, f"pyright ignores {ignored}. Fix them for pyright rather than listing them"


# What a file says to be skipped, or held to less, without being listed: mypy's own switch,
# pyright's lower levels and a rule turned down for the file, and a bare `# type: ignore` on a line
# of its own, which both checkers read as the whole file when it comes before any code. An inline
# suppression trails code on its line, so none of these reads one.
OPT_OUTS = re.compile(
    r"^# *(mypy: *ignore-errors"
    r"|pyright: *(basic|standard|off|ignore *$|report\w+ *= *(false|none|warning|information))"
    r"|type: *ignore *$)"
)


def test_no_file_skips_itself() -> None:
    skipping = sorted(
        str(path.relative_to(ROOT))
        for folder in ("shannon", "tests")
        for path in (ROOT / folder).rglob("*.py")
        if any(OPT_OUTS.match(line) for line in path.read_text(encoding="utf-8").splitlines())
    )

    assert not skipping, f"{skipping} switch a checker off for the whole file"
