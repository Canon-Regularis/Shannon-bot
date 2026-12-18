"""The commands a bot installs, as somebody in Discord can actually run them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Iterator
from typing import Any

from discord import app_commands

from shannon.discord_bot.client import ShannonBot
from tests.fakes.discord_objects import FakeInteraction


def runnable(installed: Iterable[object]) -> Iterator[app_commands.Command[Any, ..., Any]]:
    """Every command somebody can run: each flat one, and each subcommand of a group.

    A group itself is not one of them. Discord will not run `/board` bare, so a sentence naming it
    alone names nothing anybody can type - and a group has no parameters to check, so a test that
    read them off every installed entry would raise on the first group rather than check anything.
    Issue #201 made `/board` the first.
    """
    for one in installed:
        if isinstance(one, app_commands.Group):
            yield from (
                command
                for command in one.walk_commands()
                if isinstance(command, app_commands.Command)
            )
        elif isinstance(one, app_commands.Command):
            yield one


async def press(
    command: app_commands.Command[Any, ..., Any],
    interaction: FakeInteraction,
    /,
    *options: object,
    **named: object,
) -> None:
    """Run a command the way Discord does, with a stand-in for the interaction. Issue #207.

    discord.py calls a callback with whatever it resolved off the interaction, typed as nothing in
    particular, and this calls it the same way. The callback declares a `discord.Interaction` and
    the options Discord sends, and a stand-in is neither, so this is the one place a test says
    that rather than every call site saying it with a cast or a suppression.

    Nothing is lost by it that a type checker was holding. `app_commands.Command` declares its
    parameters as `...`, so no call through `.callback` was checked against them to begin with;
    and the stand-in is held to `Invocation` by the conformance table, which is the shape the
    callback's own code reads it through.
    """
    await _as_discord_calls_it(command.callback)(interaction, *options, **named)


async def typed_into[T](
    picker: Callable[..., Awaitable[T]], interaction: FakeInteraction, current: str
) -> T:
    """What an autocomplete offers somebody who has typed `current`, with a stand-in. Issue #207.

    An autocomplete is called by discord.py as a callback is, and declares a `discord.Interaction`
    for the same reason, so this says for a picker what `press` says for a command.
    """
    return await _as_discord_calls_it(picker)(interaction, current)


async def backstop(
    bot: ShannonBot, interaction: FakeInteraction, error: app_commands.AppCommandError
) -> None:
    """The bot's error handler, called the way discord.py calls it, with a stand-in. Issue #207.

    discord.py declares the handler, so its `discord.Interaction` is not ours to narrow. The
    handler wraps what it is handed in a `DiscordInvocation`, which reads only what a
    `FakeInteraction` has.
    """
    await _as_discord_calls_it(bot.tree.on_error)(interaction, error)


def _as_discord_calls_it[T](called: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
    """Something discord.py calls, typed as discord.py calls it: with whatever it resolved.

    A parameter rather than an annotated local, because pyright narrows a local to the type that
    was assigned to it and would go on reading the callable as discord.py declares it. A parameter
    keeps the type it was declared with.
    """
    return called
