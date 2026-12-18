"""The adapter every command's callback builds hands on the interaction's own parts. Issue #207.

Every command test already runs through it, since each callback wraps what it is handed. This holds
the one thing those cannot all see: that nothing is swapped or rebuilt on the way through, so a
reply sent through the wrapper is a reply sent through the interaction.
"""

from __future__ import annotations

from collections.abc import Callable

from discord import Permissions

from shannon.discord_bot.invocation import DiscordInvocation, Permits, permits
from tests.fakes.discord_objects import FakeInteraction, FakeMember


def wrapped(interaction: FakeInteraction) -> DiscordInvocation:
    """The adapter over a stand-in, built as a callback builds it over what discord.py hands it.

    `DiscordInvocation` takes a `discord.Interaction`, which no stand-in can be typed as, for the
    reason `tests.support.commands.press` gives. Built through a parameter declared as taking
    anything, which is how discord.py hands a callback the interaction in the first place.
    """
    return _built(DiscordInvocation, interaction)


def _built[T](make: Callable[..., T], interaction: FakeInteraction) -> T:
    return make(interaction)


def test_who_and_where_are_the_interactions_own() -> None:
    member = FakeMember(id=42)
    interaction = FakeInteraction(guild_id=7, channel_id=8, user=member)

    invocation = wrapped(interaction)

    assert (invocation.user, invocation.guild_id, invocation.channel_id) == (member, 7, 8)


def test_outside_a_server_both_ids_are_none() -> None:
    invocation = wrapped(FakeInteraction(guild_id=None, channel_id=None))

    assert (invocation.guild_id, invocation.channel_id) == (None, None)


def test_the_answers_go_through_the_interactions_own_response_and_followup() -> None:
    interaction = FakeInteraction()

    invocation = wrapped(interaction)

    assert invocation.response is interaction.response
    assert invocation.followup is interaction.followup


async def test_deleting_the_first_answer_deletes_the_interactions_own() -> None:
    """How a reply sent before any defer goes, which `reply_then_delete` asks for. Issue #240."""
    interaction = FakeInteraction()

    await wrapped(interaction).delete_original_response()

    assert interaction.original_deleted


def test_permits_reads_each_flag_the_commands_ask_about() -> None:
    """Each flag on its own, so one read off the wrong name cannot pass behind the others."""
    names = (
        "view_channel",
        "send_messages",
        "send_messages_in_threads",
        "manage_threads",
        "mention_everyone",
    )
    for name in names:
        read = permits(Permissions(**{name: True}))

        assert [flag for flag in names if getattr(read, flag)] == [name]

    assert permits(Permissions.none()) == Permits(
        view_channel=False,
        send_messages=False,
        send_messages_in_threads=False,
        manage_threads=False,
        mention_everyone=False,
    )
