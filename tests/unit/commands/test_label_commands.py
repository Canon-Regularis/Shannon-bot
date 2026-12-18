"""`/label` and `/unlabel`, against a stub.

Issue #104. Two things here are not like the other commands. The reply names the label as the
REPOSITORY spells it rather than as it was typed, which is the one visible sign that a typo was
caught. And these are the first commands with an autocomplete, which must answer fast and must
never raise, because Discord shows an empty box either way and nobody can tell those apart.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from shannon.commands._choices import MOST_CHOICES
from shannon.commands.labels import (
    _suggesting,
    build_label_command,
    build_unlabel_command,
)
from shannon.commands.workflow import OWN_NAMES, PRIORITY_CHOICES
from shannon.discord_bot.slash import SlashCommand
from shannon.domain.enums import Priority, Status, spoken
from shannon.domain.errors import RepositoryMismatchError
from shannon.services.locating import NotAnItemThreadError
from shannon.services.workflow import WorkflowOutcome
from tests.fakes.discord_objects import FakeInteraction, FakeMember
from tests.support.commands import press, typed_into
from tests.unit.commands.conftest import (
    FakeAccess,
    administrator,
    default_gate,
    developer,
    project_manager,
)

pytestmark = pytest.mark.unit

THREAD = 9001


def outcome(*, changed: bool = True, label: str = "bug") -> WorkflowOutcome:
    return WorkflowOutcome("acme/widget", 7, changed=changed, label=label)


class StubLabels:
    def __init__(
        self, *, result: WorkflowOutcome | None = None, error: Exception | None = None
    ) -> None:
        self.result = result or outcome()
        self.error = error
        self.calls: list[tuple[int, str, bool]] = []

    async def set_label(self, *, thread_id: int, name: str, adding: bool) -> WorkflowOutcome:
        self.calls.append((thread_id, name, adding))
        if self.error is not None:
            raise self.error
        return self.result


class StubSuggestions:
    def __init__(self, names: tuple[str, ...] = (), error: Exception | None = None) -> None:
        self.names = names
        self.error = error

    async def labels_for_thread(self, thread_id: int) -> tuple[str, ...]:
        if self.error is not None:
            raise self.error
        return self.names


def run_it(
    *,
    service: StubLabels | None = None,
    who: FakeMember | None = None,
    channel_id: int | None = THREAD,
    removing: bool = False,
    access: FakeAccess | None = None,
) -> tuple[SlashCommand, FakeInteraction, StubLabels]:
    service = service or StubLabels()
    build = build_unlabel_command if removing else build_label_command
    command = build(service, default_gate(), access or FakeAccess(), StubSuggestions())
    interaction = FakeInteraction(user=who or developer(), channel_id=channel_id)
    return command, interaction, service


class TestWhoMayRunIt:
    @pytest.mark.parametrize("who", [developer, project_manager, administrator])
    async def test_the_tiers_that_may(self, who: Callable[[], FakeMember]) -> None:
        command, interaction, service = run_it(who=who())

        await press(command, interaction, "bug")

        assert service.calls == [(THREAD, "bug", True)]

    async def test_anybody_else_is_refused_before_anything_is_written(self) -> None:
        from tests.unit.commands.conftest import member_with

        command, interaction, service = run_it(who=member_with("Reviewer"))

        await press(command, interaction, "bug")

        assert "You need one of these roles" in interaction.reply
        assert service.calls == []


class TestWhereItHasToBeRun:
    async def test_outside_a_server(self) -> None:
        command, interaction, service = run_it()
        interaction.guild_id = None

        await press(command, interaction, "bug")

        assert interaction.said == "Run this inside a server channel."
        assert service.calls == []

    async def test_with_no_channel_at_all(self) -> None:
        command, interaction, service = run_it(channel_id=None)

        await press(command, interaction, "bug")

        assert interaction.said == "Run this inside the item's thread."
        assert service.calls == []

    async def test_unlabel_takes_the_other_direction(self) -> None:
        command, interaction, service = run_it(removing=True)

        await press(command, interaction, "bug")

        assert service.calls == [(THREAD, "bug", False)]


class TestWhatItSays:
    async def test_a_label_put_on(self) -> None:
        command, interaction, _ = run_it()

        await press(command, interaction, "bug")

        assert interaction.said == "Put `bug` on acme/widget#7."

    async def test_a_label_taken_off(self) -> None:
        command, interaction, _ = run_it(removing=True)

        await press(command, interaction, "bug")

        assert interaction.said == "Took `bug` off acme/widget#7."

    async def test_it_names_the_spelling_the_repository_uses(self) -> None:
        """Typed `BUG`, wrote `bug`. Saying back what somebody typed would hide the one thing
        about that worth showing them."""
        command, interaction, _ = run_it(service=StubLabels(result=outcome(label="bug")))

        await press(command, interaction, "BUG")

        assert "`bug`" in interaction.reply
        assert "BUG" not in interaction.reply

    async def test_one_the_item_already_has(self) -> None:
        command, interaction, _ = run_it(service=StubLabels(result=outcome(changed=False)))

        await press(command, interaction, "bug")

        assert interaction.said == "acme/widget#7 already has the label `bug`, so nothing changed."

    async def test_one_the_item_does_not_have(self) -> None:
        command, interaction, _ = run_it(
            service=StubLabels(result=outcome(changed=False)), removing=True
        )

        await press(command, interaction, "bug")

        assert (
            interaction.said == "acme/widget#7 does not have the label `bug`, so nothing changed."
        )


class TestWhatItRefuses:
    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (NotAnItemThreadError("Run this inside the thread of a tracked item."), "tracked item"),
            (RepositoryMismatchError("acme/widget is not that repository any more."), "any more"),
        ],
    )
    async def test_a_refusal_is_reported_in_its_own_words(
        self, error: Exception, expected: str
    ) -> None:
        command, interaction, _ = run_it(service=StubLabels(error=error))

        await press(command, interaction, "bug")

        assert expected in interaction.reply

    async def test_anything_that_is_not_ours_is_left_to_the_handler(self) -> None:
        command, interaction, _ = run_it(service=StubLabels(error=RuntimeError("a bug")))

        with pytest.raises(RuntimeError, match="a bug"):
            await press(command, interaction, "bug")


class TestThePicker:
    async def test_it_offers_what_the_repository_has(self) -> None:
        suggest = _suggesting(StubSuggestions(("bug", "documentation")))

        found = await typed_into(suggest, FakeInteraction(channel_id=THREAD), "")

        assert [choice.value for choice in found] == ["bug", "documentation"]

    async def test_it_filters_on_what_has_been_typed(self) -> None:
        suggest = _suggesting(StubSuggestions(("bug", "documentation", "good first issue")))

        found = await typed_into(suggest, FakeInteraction(channel_id=THREAD), "doc")

        assert [choice.value for choice in found] == ["documentation"]

    async def test_it_filters_without_regard_to_case(self) -> None:
        suggest = _suggesting(StubSuggestions(("Bug",)))

        found = await typed_into(suggest, FakeInteraction(channel_id=THREAD), "bu")

        assert [choice.value for choice in found] == ["Bug"]

    async def test_it_stops_at_the_number_discord_will_take(self) -> None:
        """Discord answers an over-long list with an error rather than truncating it, so a
        repository with a real taxonomy would break the picker entirely."""
        suggest = _suggesting(StubSuggestions(tuple(f"label-{n}" for n in range(40))))

        found = await typed_into(suggest, FakeInteraction(channel_id=THREAD), "")

        assert len(found) == MOST_CHOICES

    async def test_it_says_nothing_outside_a_thread(self) -> None:
        suggest = _suggesting(StubSuggestions(("bug",)))

        assert await typed_into(suggest, FakeInteraction(channel_id=None), "") == []

    async def test_it_never_raises(self) -> None:
        """Discord shows an empty box whether the callback failed or the repository has no
        labels, and nobody can tell those apart. Raising would make a GitHub outage look like a
        repository with nothing to offer, and take the typed field down with it."""
        suggest = _suggesting(StubSuggestions(error=RuntimeError("GitHub is down")))

        assert await typed_into(suggest, FakeInteraction(channel_id=THREAD), "bug") == []


def test_every_reserved_name_can_be_picked_in_the_command_it_names() -> None:
    """The refusal tells somebody to run a command and pick a word, so every word it can
    name has to be one that command's picker actually shows.

    This replaces a test that held a table of state-to-command-name against the eight
    commands built from it. That table existed because MEDIUM's command was
    `set_med_priority` and not `set_medium_priority`, so a derived name would have been
    wrong for exactly one of the eight. With the state a choice rather than a command name,
    nothing is underivable and the table is gone; what is still worth holding is that the
    refusal cannot name a word nobody can pick.
    """
    # Status is a picker over a board's own columns now, so the names this bot offers when a
    # board cannot be read are the fixed half of what anybody can pick.
    offered = {*OWN_NAMES, *(choice.name for choice in PRIORITY_CHOICES)}

    assert offered == {
        spoken(state) for state in (*Status, *Priority) if state is not Priority.UNSET
    }


class TestWhatGitHubSays:
    """The second gate, added by issue #158."""

    async def test_a_refusal_from_github_stops_the_command(self) -> None:
        access = FakeAccess(refusal="GitHub does not have monalisa as a collaborator.")
        command, interaction, service = run_it(access=access)

        await press(command, interaction, "bug")

        assert service.calls == [], "it wrote a label after GitHub said no"
        assert "not have monalisa as a collaborator" in interaction.said

    async def test_unlabel_is_gated_too(self) -> None:
        access = FakeAccess(refusal="GitHub says no.")
        command, interaction, service = run_it(access=access, removing=True)

        await press(command, interaction, "bug")

        assert service.calls == []

    async def test_the_picker_beside_it_is_not_gated(self) -> None:
        """An autocomplete cannot reply, so there is nowhere to put a refusal - and it is asked
        once per keystroke, so gating it would be a GitHub call per letter typed. What it offers
        is a repository's label names, which are already in every thread this bot writes."""
        suggest = _suggesting(StubSuggestions(("bug", "documentation")))

        found = await typed_into(suggest, FakeInteraction(channel_id=THREAD), "")

        assert [choice.name for choice in found] == ["bug", "documentation"]
