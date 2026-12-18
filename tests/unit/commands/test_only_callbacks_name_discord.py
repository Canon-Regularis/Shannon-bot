"""Below a slash command's callback, nothing in `shannon/commands` names discord.py. Issue #207.

discord.py calls two kinds of function here: a command's callback, which it finds by the
decorator, and an autocomplete, which it calls with the interaction and what has been typed so
far. Those are the boundary. They are handed a real `discord.Interaction` and real members, roles
and channels, they wrap the interaction once in a `DiscordInvocation`, and everything they call
takes that, or a small protocol, or plain values.

Before this, the helpers took `discord.Interaction` too, and so did their tests, which is why a
stand-in could not be typed as what it stood in for and the command tests were exempt from both
type checkers. A helper that names discord.py again would undo that one call site at a time, and
nothing else would say so until a test of it could not be typed.

Module-level names are left alone: an alias such as `_choices.Suggesting` describes the boundary
rather than crossing it.
"""

from __future__ import annotations

import ast
import pathlib

COMMANDS = pathlib.Path(__file__).resolve().parents[3] / "shannon" / "commands"

# The decorators discord.py finds a callback by: `app_commands.command`, `group.command`, and
# `command.autocomplete` written as one.
_REGISTERING = frozenset({"command", "autocomplete"})

Function = ast.FunctionDef | ast.AsyncFunctionDef


def _registered(function: Function) -> bool:
    return any(
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr in _REGISTERING
        for decorator in function.decorator_list
    )


def _an_autocomplete(function: Function) -> bool:
    """Shaped as discord.py calls an autocomplete: the interaction, and `current`, the text typed.

    Read off the shape because an autocomplete here is built by a factory and attached with
    `command.autocomplete(...)(picker)`, so no decorator marks it. The second parameter is held to
    discord.py's own name for it, so a helper taking an interaction and any string is not let
    through as one.
    """
    arguments = function.args.args
    return (
        len(arguments) == 2
        and ast.unparse(arguments[0].annotation or ast.Constant(None)) == "discord.Interaction"
        and arguments[1].arg == "current"
        and ast.unparse(arguments[1].annotation or ast.Constant(None)) == "str"
    )


def _own_nodes(function: Function) -> list[ast.AST]:
    """The function's own code, signature included, and not that of functions defined inside it.

    A builder holds its command's callback, and the callback may name discord.py where the builder
    may not, so each is judged on its own lines.
    """
    found: list[ast.AST] = []
    pending: list[ast.AST] = [function.args, *function.body]
    if function.returns is not None:
        pending.append(function.returns)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        found.append(node)
        pending.extend(ast.iter_child_nodes(node))
    return found


def naming_discord() -> list[str]:
    """Every function below the boundary that names `discord`, as `path:line name`."""
    paths = sorted(COMMANDS.rglob("*.py"))
    assert paths, f"no modules found under {COMMANDS}"
    offending = []
    for path in paths:
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if _registered(function) or _an_autocomplete(function):
                continue
            if any(
                isinstance(node, ast.Name) and node.id == "discord" for node in _own_nodes(function)
            ):
                offending.append(f"{path.name}:{function.lineno} {function.name}")
    return offending


def test_only_callbacks_name_discord() -> None:
    offending = naming_discord()

    assert not offending, (
        f"{offending} name discord.py below a command's callback. Take a `DiscordInvocation`, a "
        "small protocol or plain values, and read the discord.py object in the callback"
    )


def test_the_boundary_is_found() -> None:
    """The exemption reads decorators and shapes, so it is checked against what it should see.

    Without this, a rename of discord.py's decorators would exempt nothing, every callback would
    be reported, and the fix would be to loosen the rule rather than to find out why.
    """
    registered = autocompletes = 0
    for path in sorted(COMMANDS.rglob("*.py")):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                registered += _registered(function)
                autocompletes += _an_autocomplete(function)

    assert registered >= 25, f"only {registered} decorated callbacks found"
    assert autocompletes == 3, f"{autocompletes} autocompletes found, where there are three"
