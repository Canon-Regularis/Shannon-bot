from __future__ import annotations

from unittest.mock import MagicMock

import discord
import pytest
from discord import app_commands

from shannon.commands.set_channel import build_set_channel_command
from shannon.discord_bot.slash import SlashCommand
from shannon.domain.enums import ObjectType
from shannon.domain.errors import NotRegisteredError
from shannon.services.channels import ChannelAssignment, PinnedKind
from shannon.services.sync.relocation import RelocationOutcome
from tests.fakes.discord_objects import (
    FakeGuildPermissions,
    FakeInteraction,
    FakeMember,
    FakeRole,
)
from tests.support.commands import press
from tests.support.numbers import Numbers
from tests.unit.commands.conftest import default_gate, project_manager


class StubChannels:
    def __init__(
        self,
        *,
        replaced: int | None = None,
        error: Exception | None = None,
        pinned: tuple[PinnedKind, ...] = (),
    ) -> None:
        self.replaced = replaced
        self.error = error
        self.pinned = pinned
        self.calls: list[dict[str, object]] = []

    async def assign(
        self, *, guild_id: int, object_type: ObjectType, channel_id: int
    ) -> ChannelAssignment:
        self.calls.append(
            {"guild_id": guild_id, "object_type": object_type, "channel_id": channel_id}
        )
        if self.error is not None:
            raise self.error
        return ChannelAssignment(
            repository_name="Canon-Regularis/Shannon-bot",
            object_type=object_type,
            discord_channel_id=channel_id,
            replaced=self.replaced,
            pinned=self.pinned,
        )


class StubRelocation:
    def __init__(
        self, outcome: RelocationOutcome | None = None, *, error: Exception | None = None
    ) -> None:
        self.outcome = outcome if outcome is not None else RelocationOutcome(0, 0, 0)
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def relocate(
        self, *, guild_id: int, object_type: ObjectType, channel_id: int
    ) -> RelocationOutcome:
        self.calls.append(
            {"guild_id": guild_id, "object_type": object_type, "channel_id": channel_id}
        )
        if self.error is not None:
            raise self.error
        return self.outcome


def command(service: StubChannels, relocation: StubRelocation | None = None) -> SlashCommand:
    return build_set_channel_command(
        service, relocation if relocation is not None else StubRelocation(), default_gate()
    )


def choice(value: str) -> app_commands.Choice[str]:
    return app_commands.Choice(name="issues" if value == "ISSUE" else "pull requests", value=value)


def text_channel(channel_id: int = 4242) -> MagicMock:
    stub = MagicMock(spec=discord.TextChannel)
    stub.id = channel_id
    return stub


def forum_channel(channel_id: int = 7777, *, requires_a_tag: bool = False) -> MagicMock:
    stub = MagicMock(spec=discord.ForumChannel)
    stub.id = channel_id
    # Set explicitly. Left to the mock this is a truthy Mock, so every forum would look like one
    # demanding a tag, and a forum that demands one is refused.
    stub.flags = discord.ChannelFlags(require_tag=requires_a_tag)
    return stub


async def test_a_project_manager_can_map_the_issue_channel() -> None:
    service = StubChannels()
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(service), interaction, choice("ISSUE"), text_channel())

    assert service.calls == [{"guild_id": 1, "object_type": ObjectType.ISSUE, "channel_id": 4242}]
    assert "<#4242>" in interaction.reply


async def test_an_administrator_can_map_a_channel() -> None:
    service = StubChannels()
    interaction = FakeInteraction(
        guild_id=1, user=FakeMember(guild_permissions=FakeGuildPermissions(administrator=True))
    )

    await press(command(service), interaction, choice("PR"), text_channel())

    assert service.calls[0]["object_type"] is ObjectType.PR


async def test_a_developer_cannot_map_a_channel() -> None:
    service = StubChannels()
    interaction = FakeInteraction(guild_id=1, user=FakeMember(roles=[FakeRole("Developer")]))

    await press(command(service), interaction, choice("ISSUE"), text_channel())

    assert service.calls == []
    assert "You need one of these roles to use /set_channel" in interaction.reply


async def test_replacing_a_mapping_says_how_many_threads_moved() -> None:
    """This file used to assert the opposite, and say why: Discord cannot move a thread between
    channels, so "moved" would send an admin looking for threads that never went anywhere.

    Still true of Discord, no longer true of this bot. The item gets a replacement in the right
    channel and the one it left says where it went, so the word is accurate and the clause after
    it says exactly what it means. Issue #78 is what an admin was left with otherwise: a mapping
    they had corrected and every existing thread still being written to in the wrong place.
    """
    service = StubChannels(replaced=1111)
    relocation = StubRelocation(RelocationOutcome(moved=7, failed=0, left=0))
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(service, relocation), interaction, choice("ISSUE"), text_channel())

    assert "7 threads already open moved there too" in interaction.reply
    assert "links to its replacement and is locked" in interaction.reply
    # Two claims in one: the named kind's own threads are not said to have stayed, and nothing
    # was pinned here, so the sentence about a kind left behind has not leaked in either.
    assert "stay in" not in interaction.reply


async def test_nothing_left_behind_says_so_rather_than_nothing() -> None:
    """Silence would read as the command having done only half its job."""
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(StubChannels(replaced=1111)), interaction, choice("ISSUE"), text_channel())

    assert "No threads were left in another channel." in interaction.reply


async def test_a_run_that_could_not_finish_says_to_run_it_again() -> None:
    relocation = StubRelocation(RelocationOutcome(moved=10, failed=0, left=4))
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(StubChannels(), relocation), interaction, choice("ISSUE"), text_channel())

    assert "4 are still in another channel, so run /set_channel again" in interaction.reply


async def test_one_thread_left_is_not_told_it_are_still_anywhere() -> None:
    relocation = StubRelocation(RelocationOutcome(moved=1, failed=0, left=1))
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(StubChannels(), relocation), interaction, choice("ISSUE"), text_channel())

    assert "1 thread already open moved" in interaction.reply
    assert "1 is still in another channel" in interaction.reply


async def test_failures_are_named_as_part_of_what_is_left() -> None:
    relocation = StubRelocation(RelocationOutcome(moved=2, failed=3, left=3))
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(StubChannels(), relocation), interaction, choice("ISSUE"), text_channel())

    assert "3 are still in another channel" in interaction.reply
    assert "3 could not be moved just now and are among those" in interaction.reply


class TestARunThatMovedNothing:
    """Every candidate failed, or the lookups ran out before a move. Issue #267.

    The reply used to say "0 threads already open moved there too; each old one now links to its
    replacement and is locked", which claims replacements and locks that never happened.
    """

    async def test_every_move_failing_says_none_moved_and_to_run_it_again(self) -> None:
        relocation = StubRelocation(RelocationOutcome(moved=0, failed=2, left=2))
        interaction = FakeInteraction(guild_id=1, user=project_manager())

        await press(
            command(StubChannels(), relocation), interaction, choice("ISSUE"), text_channel(4242)
        )

        assert interaction.said == (
            "Issues for Canon-Regularis/Shannon-bot will now appear in <#4242>. None of the "
            "threads already open moved. 2 are still in another channel, so run /set_channel "
            "again to carry on. 2 could not be moved just now and are among those; the log says "
            "why."
        )

    async def test_lookups_running_out_says_none_moved_and_to_run_it_again(self) -> None:
        relocation = StubRelocation(RelocationOutcome(moved=0, failed=0, left=3))
        interaction = FakeInteraction(guild_id=1, user=project_manager())

        await press(
            command(StubChannels(), relocation), interaction, choice("ISSUE"), text_channel(4242)
        )

        assert interaction.said == (
            "Issues for Canon-Regularis/Shannon-bot will now appear in <#4242>. None of the "
            "threads already open moved. 3 are still in another channel, so run /set_channel "
            "again to carry on."
        )

    async def test_one_left_is_not_told_it_are_still_anywhere(self) -> None:
        relocation = StubRelocation(RelocationOutcome(moved=0, failed=1, left=1))
        interaction = FakeInteraction(guild_id=1, user=project_manager())

        await press(
            command(StubChannels(), relocation), interaction, choice("ISSUE"), text_channel()
        )

        assert "None of the threads already open moved. 1 is still" in interaction.reply
        assert "1 could not be moved just now and is among those" in interaction.reply
        assert "locked" not in interaction.reply


async def test_a_relocation_that_failed_still_reports_the_mapping_as_written(
    numbers: Numbers,
) -> None:
    """The mapping is written before the threads are touched. Saying nothing about the half that
    worked is how somebody runs the command again and changes nothing."""
    relocation = StubRelocation(error=NotRegisteredError("This server has no repository yet."))
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(
        command(StubChannels(), relocation), interaction, choice("ISSUE"), text_channel(4242)
    )

    assert interaction.said.startswith("Issues for Canon-Regularis/Shannon-bot will now appear")
    assert "were left where they are" in interaction.reply
    # It words the error itself, so it counts it itself as well. Issue #218.
    assert numbers.counted("shannon_command_failures_total") == {("refused",): 1}


async def test_it_names_the_new_channel_and_the_kind_of_item() -> None:
    service = StubChannels(replaced=1111)
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(service), interaction, choice("ISSUE"), text_channel(4242))

    assert interaction.said.startswith("Issues for Canon-Regularis/Shannon-bot will now appear")
    assert "<#4242>" in interaction.reply


async def test_remapping_to_the_same_channel_still_moves_what_was_left_behind() -> None:
    """The mapping write is a no-op and the relocation is not, which is the point: re-running the
    command with the same channel is how somebody carries on past the cap."""
    service = StubChannels(replaced=4242)
    relocation = StubRelocation(RelocationOutcome(moved=3, failed=0, left=0))
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(service, relocation), interaction, choice("ISSUE"), text_channel(4242))

    assert relocation.calls == [
        {"guild_id": 1, "object_type": ObjectType.ISSUE, "channel_id": 4242}
    ]
    assert "3 threads already open moved there too" in interaction.reply


async def test_a_forum_channel_is_accepted() -> None:
    service = StubChannels()
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(service), interaction, choice("ISSUE"), forum_channel())

    assert service.calls[0]["channel_id"] == 7777


async def test_a_forum_that_demands_a_tag_is_refused_here_rather_than_behind_the_queue() -> None:
    """Nothing picks a tag, so Discord refuses every post, with a 400 the queue retries.

    Left to the sync path that costs the item sixteen attempts over two hours and then drops it,
    with one log line and nobody told. Here there is somebody reading the answer.
    """
    service = StubChannels()
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(service), interaction, choice("ISSUE"), forum_channel(requires_a_tag=True))

    assert service.calls == [], "it was mapped to a channel that will refuse every thread"
    assert "Require Tags" in interaction.reply


async def test_a_channel_that_cannot_hold_threads_is_refused() -> None:
    service = StubChannels()
    voice = MagicMock(spec=discord.VoiceChannel)
    voice.id = 5555
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(service), interaction, choice("ISSUE"), voice)

    assert service.calls == []
    assert "Threads cannot be opened in <#5555>." in interaction.said


async def test_an_unregistered_server_is_told_to_register_first() -> None:
    service = StubChannels(
        error=NotRegisteredError("This server has no repository yet. Run /register first.")
    )
    interaction = FakeInteraction(guild_id=1, user=project_manager())

    await press(command(service), interaction, choice("ISSUE"), text_channel())

    assert interaction.said == "This server has no repository yet. Run /register first."


async def test_running_outside_a_guild_is_refused() -> None:
    service = StubChannels()
    interaction = FakeInteraction(guild_id=None, user=project_manager())

    await press(command(service), interaction, choice("ISSUE"), text_channel())

    assert service.calls == []
    assert interaction.said == "Run this inside a server channel."


def test_every_kind_this_bot_mirrors_can_be_given_a_channel() -> None:
    """All three now. Tickets were held back until there was a project board to fill them.

    Tickets matter most here of the three: pull requests get a channel from /register and issues
    fall back to it, but a ticket with no mapping has nowhere to go at all.
    """
    from shannon.commands.set_channel import CHOICES

    assert [c.value for c in CHOICES] == ["PR", "ISSUE", "TICKET"]


@pytest.mark.parametrize("value", ["PR", "ISSUE", "TICKET"])
def test_every_offered_choice_is_a_real_object_type(value: str) -> None:
    assert ObjectType(value)


def test_nothing_this_bot_mirrors_is_left_off_the_list() -> None:
    """The other direction, so a fourth kind cannot be added and quietly left unmappable."""
    from shannon.commands.set_channel import CHOICES

    assert {c.value for c in CHOICES} == {kind.value for kind in ObjectType}


class TestAKindLeftWhereItWas:
    """`/set_channel pull requests` gives issues a channel of its own, at the one they had been
    borrowing, so that they stop following pull requests around (#134).

    That is a durable mapping the admin never asked for. Unsaid, it surfaces much later as this
    bot apparently ignoring a fallback they still believe is in force.
    """

    async def test_it_names_the_kind_the_channel_and_the_way_to_move_it(self) -> None:
        service = StubChannels(pinned=(PinnedKind(ObjectType.ISSUE, 98),))
        interaction = FakeInteraction(guild_id=1, user=project_manager())

        await press(command(service), interaction, choice("PR"), text_channel())

        assert "Issues stay in <#98>" in interaction.reply
        assert "/set_channel issues moves them" in interaction.reply

    async def test_it_says_so_even_when_the_move_failed(self) -> None:
        """The pin is written inside `assign`, which succeeded; only the relocation after it
        did not. Reporting just the failure would leave the durable half unmentioned."""
        service = StubChannels(pinned=(PinnedKind(ObjectType.ISSUE, 98),))
        relocation = StubRelocation(error=NotRegisteredError("gone"))
        interaction = FakeInteraction(guild_id=1, user=project_manager())

        await press(command(service, relocation), interaction, choice("PR"), text_channel())

        assert "Issues stay in <#98>" in interaction.reply
        assert "left where they are" in interaction.reply

    async def test_nothing_pinned_adds_no_sentence(self) -> None:
        """The commonest case by far: every kind already has a channel of its own."""
        interaction = FakeInteraction(guild_id=1, user=project_manager())

        await press(command(StubChannels()), interaction, choice("PR"), text_channel())

        assert "stay in" not in interaction.reply
