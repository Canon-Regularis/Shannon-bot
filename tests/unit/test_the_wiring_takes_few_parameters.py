"""No function in `container.py` takes more than eight parameters. Issue #209.

The wiring is one file of small builders, one per concern, and `build_container` calls each with
what it needs. `_commands` had grown to nineteen parameters, eighteen collaborators and a flag, and
a call that long is one where two arguments of the same type can swap places with nothing to say
so. It now takes its collaborators in three groups and the conversation log. This holds every
function in the file to one limit, methods and nested functions included, so none drifts back.
"""

from __future__ import annotations

import ast
import pathlib

CONTAINER = pathlib.Path(__file__).resolve().parents[2] / "shannon" / "container.py"

# The issue's limit. Every builder but `_commands` already took six or fewer.
MOST_PARAMETERS = 8


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    arguments = function.args
    return (
        len(arguments.posonlyargs)
        + len(arguments.args)
        + len(arguments.kwonlyargs)
        + (arguments.vararg is not None)
        + (arguments.kwarg is not None)
    )


def _too_long(source: str) -> list[str]:
    """Each function over the limit, wherever it is defined, with how many parameters it takes."""
    return [
        f"{node.name} takes {_parameters(node)}"
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and _parameters(node) > MOST_PARAMETERS
    ]


def test_no_builder_in_the_wiring_takes_more_than_eight_parameters() -> None:
    assert _too_long(CONTAINER.read_text(encoding="utf-8")) == []


def test_a_builder_over_the_limit_is_named() -> None:
    """The check itself, on a builder written to fail it, so a passing run means something."""
    source = (
        "def _commands(a, b, c, /, d, e, *rest, f, g, h, **more):\n"
        "    pass\n"
        "class Wiring:\n"
        "    def build(self, a, b, c, d, e, f, g, h):\n"
        "        def inner(a, b, c, d, e, f, g, h, i):\n"
        "            pass\n"
    )

    assert sorted(_too_long(source)) == ["_commands takes 10", "build takes 9", "inner takes 9"]
