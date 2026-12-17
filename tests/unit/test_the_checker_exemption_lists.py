"""Every file mypy exempts, pyright exempts too.

mypy and pyright each keep a list of test files they do not check yet, and the two had drifted:
files sat on one list and not the other, with nothing saying whether that was meant (#206). The
rule now is that mypy's list is part of pyright's. pyright may list more, and pyproject.toml says
why those are only on its list. A listed file that no longer exists also fails here, so an entry
cannot outlive its file.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parents[2]


def config() -> dict[str, Any]:
    with (ROOT / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)


def path_of(module: str) -> str:
    """The file a dotted module name is read from, as pyright's list spells it."""
    base = module.replace(".", "/")
    return f"{base}/__init__.py" if (ROOT / base).is_dir() else f"{base}.py"


def mypy_exempt() -> set[str]:
    """The files under a mypy override that switches checking off."""
    exempt: set[str] = set()
    for override in config().get("tool", {}).get("mypy", {}).get("overrides", []):
        if override.get("ignore_errors"):
            modules = override["module"]
            exempt.update(path_of(m) for m in ([modules] if isinstance(modules, str) else modules))
    return exempt


def pyright_exempt() -> set[str]:
    return set(config().get("tool", {}).get("pyright", {}).get("ignore", []))


def test_every_file_mypy_exempts_pyright_exempts_too() -> None:
    only_mypy = mypy_exempt() - pyright_exempt()

    assert not only_mypy, (
        f"exempt from mypy but checked by pyright: {sorted(only_mypy)}. Fix them for mypy, or "
        "list them for pyright too"
    )


def test_every_exempt_file_exists() -> None:
    missing = sorted(p for p in mypy_exempt() | pyright_exempt() if not (ROOT / p).is_file())

    assert not missing, f"listed as exempt but not there: {missing}. Take them off the lists"
