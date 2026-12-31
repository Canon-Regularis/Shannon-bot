"""`shannon/services/` imports nothing above it, and nothing below it imports services. #273.

Services is where the commands and the API reach down to, so it is where an upward import would
creep in first: a service handed what a command needs is one import away from the command itself.
The contracts under `[tool.importlinter]` hold the layer order now (#203). This file holds what
they cannot say: the one `httpx` import, the sync below the workflow, and the queries in the
stores. A contract sees an outside package only by its top name, so it cannot tell SQLAlchemy's
session from its query builders.
"""

from __future__ import annotations

import ast
import pathlib

# Found from this file rather than the working directory, as `test_domain_imports_nothing_else`
# explains: a relative glob run from anywhere else matches nothing and passes.
SHANNON = pathlib.Path(__file__).resolve().parents[3] / "shannon"
SERVICES = SHANNON / "services"

# The layers above services, and the frameworks only they may use. `httpx` is here so that its
# one use below is an exception written down, and not a rule nobody holds.
_ABOVE = (
    "shannon.api",
    "shannon.commands",
    "shannon.runtime",
    "shannon.container",
    "shannon.main",
    "shannon.worker",
)
_FRAMEWORKS = ("discord", "fastapi", "starlette", "uvicorn", "httpx")

# Each exception, as (path under shannon/, module). Verification asks GitHub who signed in itself.
_ALLOWED = {("services/verification.py", "httpx")}

# What a service may take from SQLAlchemy: the session it is handed, and the errors a commit
# raises. The queries are the stores'. #204.
_SESSION = ("sqlalchemy.ext.asyncio", "sqlalchemy.exc")

# Each exception, as (path under shannon/, module). The advisory lock has no table behind it, so
# no store owns it.
_QUERIES_ALLOWED = {("services/sync/one_at_a_time.py", "sqlalchemy")}


def _under(module: str, names: tuple[str, ...]) -> bool:
    return any(module == name or module.startswith(f"{name}.") for name in names)


def _refused(module: str) -> bool:
    """A layer above, a framework, or a relative import, which could climb out of the package."""
    return module.startswith(".") or _under(module, _ABOVE) or _under(module, _FRAMEWORKS)


def _imported(node: ast.AST) -> list[str]:
    """What one statement imports. A relative import is reported as written.

    An absolute `from` import is reported both as its module and as each name under it, since
    `from shannon import container` names the layer only in the name: by its module alone it
    reads as `shannon`, which every rule here lets through. A name that is a class, not a
    module, then reads as one more part under its module, which the dotted match in `_under`
    still places correctly.
    """
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        if node.level or node.module is None:
            return ["." * node.level + (node.module or "")]
        return [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
    return []


def _imports_under(package: pathlib.Path) -> list[tuple[str, str]]:
    """Every import in a package, as (path under shannon/, module)."""
    paths = sorted(package.rglob("*.py"))
    assert paths, f"no modules found under {package}"
    return [
        (path.relative_to(SHANNON).as_posix(), name)
        for path in paths
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        for name in _imported(node)
    ]


def test_services_import_nothing_above_them() -> None:
    imports = _imports_under(SERVICES)
    refused = [(path, name) for path, name in imports if _refused(name)]

    offenders = [
        (path, name) for path, name in refused if (path, name.split(".")[0]) not in _ALLOWED
    ]
    assert offenders == [], (
        f"services import {offenders}. A service is handed what it needs through a Protocol it "
        "declares; the layer above builds the real thing and passes it down."
    )
    unused = _ALLOWED - {(path, name.split(".")[0]) for path, name in refused}
    assert unused == set(), f"{unused} are allowed but no longer imported, so drop them"


def test_the_sync_never_imports_the_workflow() -> None:
    """The workflow drives the sync, so the sync reaching back up is a cycle waiting to happen.

    `/regenerate` borrowed the workflow's refusal for a board card once; it now raises the thread
    error from `locating`, and this keeps the next borrowing out.
    """
    offenders = [
        (path, name)
        for path, name in _imports_under(SERVICES / "sync")
        if _under(name, ("shannon.services.workflow",))
    ]

    assert offenders == [], (
        f"{offenders} import the workflow. What the sync and the workflow both need lives below "
        "them, in locating or in the sync itself."
    )


def test_services_build_no_query() -> None:
    """A service opens the transaction; the stores it builds on that session hold the SQL.

    `/unregister` once deleted the repository row itself. The delete moved into its store in
    #273, and this keeps the next query out. A row type from `shannon.db.models` is fine: with
    nothing from SQLAlchemy but the session, a service cannot build a query from it.
    """
    builds = [
        (path, name)
        for path, name in _imports_under(SERVICES)
        if _under(name, ("sqlalchemy",)) and not _under(name, _SESSION)
    ]

    offenders = [
        (path, name) for path, name in builds if (path, name.split(".")[0]) not in _QUERIES_ALLOWED
    ]
    assert offenders == [], (
        f"services import {offenders}. A service takes only the session and its errors from "
        "SQLAlchemy; the query belongs in a store under shannon/db/stores/."
    )
    unused = _QUERIES_ALLOWED - {(path, name.split(".")[0]) for path, name in builds}
    assert unused == set(), f"{unused} are allowed but no longer imported, so drop them"


def test_nothing_below_services_imports_them() -> None:
    offenders = [
        (path, name)
        for package in (SHANNON / "db", SHANNON / "discord_bot")
        for path, name in _imports_under(package)
        # A relative import too, which could climb into services without naming them.
        if name.startswith(".") or _under(name, ("shannon.services",))
    ]

    assert offenders == [], (
        f"{offenders} import services. The database and the Discord gateway are below them, so "
        "what both need belongs down here, or in shannon/domain."
    )
