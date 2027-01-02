from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import aiohttp
import discord
import pytest
from discord import app_commands

from shannon.commands._replies import UNEXPECTED, comes_right, reply_for, words_for
from shannon.discord_bot.client import ShannonBot
from shannon.discord_bot.errors import (
    ChannelNotFoundError,
    DiscordGatewayError,
    DiscordPermissionError,
    DiscordUnreachableError,
    ThreadStartedWithoutPermissionError,
)
from shannon.discord_bot.panels import Accent
from shannon.discord_bot.responses import OWED, REFUSED, done, refused, reply
from shannon.discord_bot.safe_text import MESSAGE_LIMIT
from shannon.domain.errors import ItemNotReadyError, NotInstalledError, NotRegisteredError
from shannon.github.errors import (
    GitHubAuthError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubUnavailableError,
)
from shannon.services.boards import BoardMovedError, BoardTakenError
from shannon.services.linking import NoTeamsHereError
from shannon.services.reminders.book import TooManyRemindersError
from shannon.services.sync.one_at_a_time import ItemBusyError
from tests.fakes.discord_objects import FakeInteraction, FakeResponse
from tests.support.commands import backstop
from tests.support.numbers import Numbers

COMMAND_FAILURES = "shannon_command_failures_total"


def wrapped(error: Exception) -> app_commands.CommandInvokeError:
    """What discord.py hands its error handler: the real error inside a wrapper."""
    return app_commands.CommandInvokeError(MagicMock(name="command"), error)


def a_command(name: str) -> app_commands.Command[Any, ..., Any]:
    """A real slash command, because a mock's `qualified_name` is a mock.

    `MagicMock(name="x").qualified_name` is another mock, and its repr contains the mock's own
    name, so `assert "x" in caplog.text` passes whether the handler read that attribute or not.
    """

    # Never called. `app_commands.Command` only needs one to exist, and all this test reads off
    # the result is its name.
    async def callback(interaction: discord.Interaction) -> None: ...

    return app_commands.Command(name=name, description="for the log line", callback=callback)


class TestReadingAnError:
    def test_a_known_error_gets_its_own_message(self) -> None:
        assert words_for(NotRegisteredError("Run /register first.")) == "Run /register first."

    def test_the_kind_of_item_is_named(self) -> None:
        assert words_for(GitHubNotFoundError("gone"), noun="issue") == (
            "GitHub could not find that issue."
        )

    def test_the_most_specific_match_wins(self) -> None:
        """GitHubNotFoundError is a GitHubError, and only one of the two answers is useful."""
        assert "could not find" in words_for(GitHubNotFoundError("gone"))
        assert "could not be reached" in words_for(GitHubUnavailableError("timed out"))

    def test_a_spent_quota_says_when_to_come_back_rather_than_that_github_is_down(self) -> None:
        """GitHub answered. It said no, and it said when to ask again, and the client already
        works that out. Reporting it as unreachable told the person nothing they could use."""
        answer = words_for(GitHubRateLimitError("slow down", retry_after=1800))

        assert "rate limit" in answer
        assert "about 30 minutes" in answer
        assert "could not be reached" not in answer

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (1, "Try again in a minute."),
            (60, "Try again in a minute."),
            (61, "Try again in about 2 minutes."),
            (1800, "Try again in about 30 minutes."),
        ],
    )
    def test_the_wait_is_rounded_up_and_read_in_minutes(self, seconds: int, expected: str) -> None:
        """Rounded up, because telling somebody to wait less than the truth earns a second
        refusal, and a single minute reads differently from several."""
        assert words_for(GitHubRateLimitError("slow down", retry_after=seconds)).endswith(expected)

    def test_a_quota_with_no_stated_wait_still_says_something_useful(self) -> None:
        assert words_for(GitHubRateLimitError("slow down")) == (
            "GitHub's rate limit is spent. Try again shortly."
        )

    def test_a_refused_token_points_at_the_admin_rather_than_at_the_network(self) -> None:
        """Nobody running a command can fix this one, so the message has to say whose it is."""
        answer = words_for(GitHubAuthError("GitHub refused the request for /repos/a/b (403)"))

        assert "admin" in answer
        assert "could not be reached" not in answer
        assert "/repos/a/b" not in answer, "the API path is no use to a person in Discord"

    def test_something_unrecognised_gets_the_catch_all(self) -> None:
        assert words_for(RuntimeError("connection pool exhausted")) == UNEXPECTED

    def test_an_error_discord_wrapped_is_still_recognised(self) -> None:
        """Without unwrapping, everything reaching the tree handler reads as the catch-all."""
        assert words_for(wrapped(NotRegisteredError("Run /register first."))) == (
            "Run /register first."
        )

    def test_a_wrapped_gateway_failure_is_recognised_too(self) -> None:
        assert "Discord refused the update" in words_for(wrapped(DiscordGatewayError("no")))

    def test_a_missing_permission_says_it_is_a_permission(self) -> None:
        """The likeliest thing to go wrong on a new server, and nobody in the thread can wait it
        out. It used to read as a refusal, with discord.py's error code echoed after it."""
        answer = words_for(
            DiscordPermissionError("403 Forbidden (error code: 50013): Missing Permissions")
        )

        assert "permission" in answer
        assert "admin" in answer
        assert "50013" not in answer, "a Discord error code is no use to a person in Discord"

    def test_a_thread_refused_its_first_message_says_it_is_a_permission(self) -> None:
        """Issue #269. It is an empty thread as well, and so a gateway error too, so the order of
        the rows is what keeps discord.py's 403 text out of the reply."""
        answer = words_for(
            ThreadStartedWithoutPermissionError(
                "Discord will not let the bot post the first message: 403 Forbidden "
                "(error code: 50001): Missing Access",
                thread_id=500,
            )
        )

        assert answer.startswith("Discord will not let this bot do that here.")
        assert "50001" not in answer

    def test_a_channel_that_has_gone_names_the_command_that_fixes_it(self) -> None:
        answer = words_for(ChannelNotFoundError("Channel 12345 is not there"), noun="issue")

        assert "/set_channel" in answer
        assert "12345" not in answer, "a snowflake is no use to a person in Discord"

    def test_an_ordinary_refusal_is_still_an_ordinary_refusal(self) -> None:
        """Both of the rows above are a gateway error, so the order of the three decides this."""
        answer = words_for(DiscordGatewayError("Discord refused to update the thread: 503"))

        assert answer == "Discord refused the update. Discord refused to update the thread: 503"

    def test_discord_not_reached_is_not_called_a_refusal(self) -> None:
        """Issue #269. A dropped connection used to escape as the catch-all; mapped to a gateway
        error, it would read "Discord refused the update. could not reach Discord ...", which
        says two contradictory things and ends in an aiohttp class name."""
        answer = words_for(
            DiscordUnreachableError(
                "could not reach Discord to update the thread: ServerDisconnectedError "
                "Server disconnected"
            )
        )

        assert answer == "Discord could not be reached."
        assert reply_for(DiscordUnreachableError("x")).accent == Accent.FAILED

    def test_a_wrapped_unknown_still_gets_the_catch_all(self) -> None:
        assert words_for(wrapped(RuntimeError("boom"))) == UNEXPECTED


class TestTheColourOfARefusal:
    """A bar that says what KIND of no this is before the sentence under it has been read."""

    @pytest.mark.parametrize(
        "error",
        [
            GitHubRateLimitError("slow down", retry_after=60),
            ItemNotReadyError("still being set up"),
            TooManyRemindersError("One has to go off before you can set another."),
        ],
    )
    def test_one_that_comes_right_on_its_own_is_amber(self, error: Exception) -> None:
        assert reply_for(error).accent == Accent.MEDIUM

    @pytest.mark.parametrize(
        "error",
        [
            GitHubAuthError("refused"),
            NotRegisteredError("Run /register first."),
            RuntimeError("boom"),
        ],
    )
    def test_one_somebody_has_to_put_right_is_red(self, error: Exception) -> None:
        assert reply_for(error).accent == Accent.FAILED

    @pytest.mark.parametrize(
        "error",
        [
            GitHubRateLimitError("slow down", retry_after=60),
            ItemNotReadyError("still being set up"),
            ItemBusyError("Item 1 is being changed by something else."),
            TooManyRemindersError("One has to go off before you can set another."),
        ],
    )
    def test_one_that_comes_right_is_amber_when_discord_wrapped_it_too(
        self, error: Exception
    ) -> None:
        """Issue #267. The words were read off the error inside the wrapper and the mark off the
        wrapper, so one that escaped a command got the right sentence behind the red mark."""
        assert comes_right(wrapped(error)) is True
        assert reply_for(wrapped(error)).accent == Accent.MEDIUM

    def test_a_wrapped_one_somebody_has_to_put_right_is_still_red(self) -> None:
        assert comes_right(wrapped(GitHubAuthError("refused"))) is False
        assert reply_for(wrapped(GitHubAuthError("refused"))).accent == Accent.FAILED

    def test_the_rule_the_mark_follows_is_the_one_comes_right_gives(self) -> None:
        """One rule, asked by the tier guard as well, so the two cannot come to disagree (#267)."""
        assert comes_right(GitHubRateLimitError("slow down")) is True
        assert comes_right(GitHubUnavailableError("timed out")) is False
        assert comes_right(RuntimeError("boom")) is False

    def test_the_words_are_the_ones_the_table_gives_behind_the_mark(self) -> None:
        """The bar and the mark are the whole of what the card adds to the table's sentence.

        Both are added in one place, so a refusal cannot word its own tone; what the table says
        arrives verbatim behind it (#147).
        """
        error = NotRegisteredError("Run /register first.")

        assert reply_for(error).text == f"{REFUSED} {words_for(error)}"


class TestTheBackstop:
    """Each command answers what it expects. This answers everything else."""

    async def test_an_unexpected_error_still_gets_a_reply(self) -> None:
        bot = ShannonBot(explain_error=reply_for)
        interaction = FakeInteraction()

        await backstop(bot, interaction, wrapped(RuntimeError("pool exhausted")))

        assert interaction.said == UNEXPECTED

    async def test_a_known_error_that_escaped_gets_its_real_message(self) -> None:
        bot = ShannonBot(explain_error=reply_for)
        interaction = FakeInteraction()

        await backstop(bot, interaction, wrapped(NotRegisteredError("Run /register first.")))

        assert interaction.said == "Run /register first."

    async def test_a_spent_quota_that_escaped_is_amber_with_the_wait(self) -> None:
        """Issue #267: the backstop only ever sees a wrapped error, and this one used to be red."""
        bot = ShannonBot(explain_error=reply_for)
        interaction = FakeInteraction()

        await backstop(bot, interaction, wrapped(GitHubRateLimitError("x", retry_after=120)))

        assert interaction.mark == OWED
        assert interaction.said == "GitHub's rate limit is spent. Try again in about 2 minutes."

    async def test_an_interaction_that_has_gone_away_is_not_worth_raising_over(self) -> None:
        """The handler raising would log a second traceback and still tell nobody."""
        bot = ShannonBot(explain_error=reply_for)
        interaction = FakeInteraction()
        interaction.response = GoneResponse()

        await backstop(bot, interaction, wrapped(RuntimeError("boom")))

    async def test_it_says_which_command_failed_in_the_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The name, not just that one failed. This is one handler for every command and the
        frames under it are discord.py's own dispatch, so without the name the log says an
        unknown command broke and leaves the operator nothing to run again.

        Built from a real `app_commands.Command` on purpose. A `MagicMock` answers `.qualified_
        name` with another mock whose repr contains almost any substring asked of it, so this
        assertion would have held against a handler that logged nothing of the sort.
        """
        bot = ShannonBot(explain_error=reply_for)
        with caplog.at_level("ERROR", logger="shannon.discord_bot.client"):
            await backstop(
                bot,
                FakeInteraction(command=a_command("refresh")),
                wrapped(RuntimeError("boom")),
            )

        assert "the slash command refresh failed" in caplog.text
        assert "boom" in caplog.text

    async def test_an_interaction_with_no_command_is_still_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Discord can hand back an interaction it could not resolve, and a backstop that reads
        the name off nothing would raise inside the handler that exists to stop exactly that."""
        bot = ShannonBot(explain_error=reply_for)
        with caplog.at_level("ERROR", logger="shannon.discord_bot.client"):
            await backstop(bot, FakeInteraction(), wrapped(RuntimeError("boom")))

        assert "the slash command (unknown) failed" in caplog.text


class TestWhatIsCounted:
    """Issue #218. A command that failed, by what caused it."""

    @pytest.mark.parametrize(
        ("error", "cause"),
        [
            (GitHubRateLimitError("slow down"), "github_rate_limit"),
            (GitHubAuthError("no"), "github_auth"),
            (GitHubUnavailableError("timed out"), "github_unavailable"),
            (GitHubNotFoundError("gone"), "github_other"),
            (DiscordPermissionError("no"), "discord_permission"),
            (ThreadStartedWithoutPermissionError("no", thread_id=1), "discord_permission"),
            (DiscordGatewayError("no"), "discord"),
            # discord.py's own, which answering a command raises.
            (discord.NotFound(MagicMock(status=404), "unknown interaction"), "discord"),
            (discord.Forbidden(MagicMock(status=403), "no"), "discord_permission"),
            (aiohttp.ClientConnectionError("gone"), "discord"),
            (NotRegisteredError("Run /register first."), "refused"),
            (RuntimeError("a bug"), "unexpected"),
        ],
        ids=lambda value: type(value).__name__ if isinstance(value, Exception) else value,
    )
    async def test_one_that_escaped_is_counted_once(
        self, numbers: Numbers, error: Exception, cause: str
    ) -> None:
        await backstop(ShannonBot(explain_error=reply_for), FakeInteraction(), wrapped(error))

        assert numbers.counted(COMMAND_FAILURES) == {(cause,): 1}

    async def test_one_whose_reply_did_not_arrive_still_failed(self, numbers: Numbers) -> None:
        interaction = FakeInteraction()
        interaction.response = GoneResponse()

        await backstop(
            ShannonBot(explain_error=reply_for), interaction, wrapped(RuntimeError("boom"))
        )

        assert numbers.counted(COMMAND_FAILURES) == {("unexpected",): 1}

    async def test_an_option_that_cannot_be_read_is_for_the_person_to_put_right(
        self, numbers: Numbers
    ) -> None:
        """Somebody who has left the server, for an option that takes a member. Not wrapped."""
        error = app_commands.TransformerError(
            "7", discord.AppCommandOptionType.user, MagicMock(name="transformer")
        )

        await backstop(ShannonBot(explain_error=reply_for), FakeInteraction(), error)

        assert numbers.counted(COMMAND_FAILURES) == {("refused",): 1}

    async def test_a_command_whose_reply_about_it_fails_too_is_one_failure(
        self, numbers: Numbers
    ) -> None:
        """The reply's error leaves the command, and the handler for everything else gets it."""
        interaction = FakeInteraction()
        interaction.response = GoneResponse()

        async def command() -> None:
            try:
                raise GitHubRateLimitError("slow down")
            except GitHubRateLimitError as error:
                await reply(interaction, reply_for(error))

        with pytest.raises(discord.NotFound) as escaped:
            await command()
        await backstop(ShannonBot(explain_error=reply_for), interaction, wrapped(escaped.value))

        assert numbers.counted(COMMAND_FAILURES) == {("github_rate_limit",): 1}

    def test_only_reading_the_words_or_the_colour_counts_nothing(self, numbers: Numbers) -> None:
        words_for(RuntimeError("boom"))
        comes_right(RuntimeError("boom"))

        assert numbers.counted(COMMAND_FAILURES) == {}


class GoneResponse(FakeResponse):
    """An interaction Discord no longer knows, which refuses every answer sent to it."""

    async def send_message(self, *_args: object, **_kwargs: object) -> None:
        raise discord.NotFound(MagicMock(status=404), "unknown interaction")


class TestARepliesThatWouldNotFit:
    """Several replies quote back what the person typed, and an argument can be far too long."""

    async def test_an_enormous_reply_is_trimmed_to_discord_s_limit(self) -> None:
        interaction = FakeInteraction()

        await reply(interaction, refused("x" * 5000))

        assert len(interaction.reply) <= MESSAGE_LIMIT
        assert interaction.said.endswith("…")

    async def test_the_mark_is_inside_what_gets_trimmed(self) -> None:
        """Cut after the mark goes on rather than before, or a reply exactly at the limit grows
        by two characters on its way out and Discord refuses the whole thing."""
        interaction = FakeInteraction()

        await reply(interaction, refused("x" * MESSAGE_LIMIT))

        assert interaction.mark == REFUSED
        assert len(interaction.reply) <= MESSAGE_LIMIT

    async def test_an_ordinary_reply_is_untouched(self) -> None:
        interaction = FakeInteraction()

        await reply(interaction, done("Registered owner/repo."))

        assert interaction.said == "Registered owner/repo."


def test_a_repository_the_app_cannot_see_says_so_instead_of_saying_it_is_missing() -> None:
    """Issue #98, at the seam where it was actually visible to anybody.

    GitHub answers 404 both for a repository that does not exist and for one the caller may not
    see, so a private repository used to be reported as "GitHub could not find that repository"
    and the person went and checked a link that was perfectly correct. This row sits above the 404
    row in the table, and the table is ordered most specific first.
    """
    said = words_for(
        NotInstalledError("This bot cannot see acme/secret. Install the GitHub App on it."),
        noun="repository",
    )

    assert said == "This bot cannot see acme/secret. Install the GitHub App on it."


def test_it_is_matched_before_the_404_that_used_to_claim_it() -> None:
    """The ordering is the whole fix, and it is not visible from the row itself. Both errors reach
    this table and the first match wins, so a row added below the 404 would never be reached."""
    from shannon.commands._replies import _REPLIES

    kinds = [kind for kind, _ in _REPLIES]

    assert kinds.index(NotInstalledError) < kinds.index(GitHubNotFoundError)


def test_a_personal_repository_s_refusal_says_why_instead_of_something_went_wrong() -> None:
    """`/link_team` raised this with a whole sentence behind it and the table had no row, so the
    person who ran it was told "Something went wrong here" and never heard that only an
    organisation has teams. Red rather than amber: whose account owns the repository does not
    change by waiting."""
    error = NoTeamsHereError("octocat is a personal account, and only an organisation has teams.")

    panel = reply_for(error, noun="team")

    assert words_for(error, noun="team") == (
        "octocat is a personal account, and only an organisation has teams."
    )
    assert panel.accent == Accent.FAILED
    assert (
        panel.text
        == f"{REFUSED} octocat is a personal account, and only an organisation has teams."
    )


class TestABoardSomethingElseHolds:
    """`/board link` answered these two itself because the table had no row for them. The rows
    keep the sentence each was raised with, word for word, so it can stop doing that (#267)."""

    @pytest.mark.parametrize(
        "error",
        [
            BoardTakenError("Board 3 already mirrors acme/other. Unlink it there first."),
            BoardMovedError("acme/widgets moved to umbrella/widgets while its board was opening."),
        ],
        ids=["taken", "moved"],
    )
    def test_the_member_reads_the_sentence_it_was_raised_with_in_red(
        self, error: BoardTakenError | BoardMovedError
    ) -> None:
        panel = reply_for(error, noun="board")

        assert words_for(error, noun="board") == error.message
        assert panel.accent == Accent.FAILED
        assert panel.text == f"{REFUSED} {error.message}"
