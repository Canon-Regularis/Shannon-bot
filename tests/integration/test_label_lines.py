"""A label going on or coming off says so in the thread.

The metadata block already lists every label and is rewritten on every delivery, so the state was
never wrong. What was missing is that a Discord edit is silent: it posts no message, notifies
nobody and does not bump the thread, so tagging an item looked from the channel exactly like
nothing happening. Reported as issue #62 after watching it happen in a real server.

Only in a thread that asked for them, since issue #163, so every test below about a line that IS
said asks first.
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shannon.db.models import MirroredNote, Repository, TrackedItem
from shannon.discord_bot import formatting
from shannon.discord_bot.errors import DiscordGatewayError, DiscordPermissionError
from shannon.discord_bot.formatting import format_label_change
from shannon.domain.errors import PermanentError
from shannon.domain.tracking import TrackedEvent
from shannon.github.webhooks.events import WebhookOutcome
from shannon.github.webhooks.issues import parse_issue_event
from shannon.services.sync.items import build_item_handler, build_item_sync
from shannon.services.sync.label_lines import LabelLine
from shannon.services.sync.policies import IssuePolicy
from shannon.services.sync.shutting import KeepsThreadsShut
from tests.fakes.threads import FakeThreadGateway
from tests.support import github_payloads as payloads
from tests.support.db import track
from tests.support.signing import post
from tests.support.stack import build_http_client, build_stack

pytestmark = pytest.mark.integration


# Read off the renderer rather than restated. "Tag " stopped being the one lead when the line
# split into three groups, and pasting the marks here instead would be a filter that quietly
# matches nothing the moment one of them gains or loses a variation selector: every assertion
# below would then pass against an empty list.
MARKS = (
    *formatting._PRIORITY_MARKS.values(),
    formatting._PRIORITY_GONE,
    formatting._STATUS_MARK,
    formatting._TAG_MARK,
)


def lines(threads: FakeThreadGateway) -> list[str]:
    return [body for _, body in threads.posts if body.startswith(MARKS)]


def labelled(action: str, name: str) -> dict:
    """An issue event carrying the label that moved, the way GitHub sends one.

    The payload helper builds only the inner issue, so the top-level `label` is added here. That
    is the whole of what separates these two actions from every other: one delivery, one label,
    named where nothing else names it.

    A test about the claim wants a name the opening block never showed, because a name it did
    show is suppressed on purpose and the line would be missing for that reason instead of the
    one under test. `bug` is the helper's default and is exactly the wrong choice.
    """
    payload = payloads.issue_event(action, labels=[{"name": name}])
    payload["label"] = {"name": name, "color": "d73a4a"}
    return payload


async def asking_for_tag_lines(
    sessionmaker: async_sessionmaker[AsyncSession], threads: FakeThreadGateway
) -> None:
    """What `/track labels on` leaves behind in the one thread a test opened. Issue #163."""
    await track(sessionmaker, thread_id=threads.created[0].thread_id, on=(TrackedEvent.LABELS,))


async def with_a_thread(client, container, threads: FakeThreadGateway) -> None:
    """The issue's thread open, and asking for tag lines."""
    await post(client, "issues", payloads.issue_event("opened"), delivery="issue-1")
    await container.worker.run_once()
    await asking_for_tag_lines(container.sessionmaker, threads)


async def test_a_label_going_on_says_so(registered: Repository, db_engine: AsyncEngine) -> None:
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container, threads)
        await post(client, "issues", labelled("labeled", "high priority"), delivery="tag-1")
        await container.worker.run_once()

    assert lines(threads) == ["🔴 **Priority set:** `high priority`"]


async def test_a_label_coming_off_says_so(registered: Repository, db_engine: AsyncEngine) -> None:
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container, threads)
        await post(client, "issues", labelled("unlabeled", "wontfix"), delivery="tag-1")
        await container.worker.run_once()

    assert lines(threads) == ["🏷️ Tag `wontfix` removed."]


async def test_a_label_the_opening_block_already_showed_says_nothing(
    registered: Repository, db_engine: AsyncEngine
) -> None:
    """`bug` is on the issue when it is opened, so the block that went up a moment ago lists it.

    GitHub sends the `labeled` delivery for it beside the `opened` one rather than folding the
    two together, which is why anything ever said it at all. Issue #81.
    """
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container, threads)
        await post(client, "issues", labelled("labeled", "bug"), delivery="tag-1")
        await container.worker.run_once()

    assert lines(threads) == []


async def test_a_label_that_came_off_and_went_back_on_is_said_both_times(
    registered: Repository, db_engine: AsyncEngine
) -> None:
    """Taking `bug` off is news even though the block showed it, and once a reader has been told
    it is gone, putting it back is news again.

    What keeps those apart is that the set follows the LINES rather than the labels: a line
    saying a tag came off takes the name out of it.
    """
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container, threads)
        await post(client, "issues", labelled("unlabeled", "bug"), delivery="tag-1")
        await container.worker.run_once()
        await post(client, "issues", labelled("labeled", "bug"), delivery="tag-2")
        await container.worker.run_once()

    assert lines(threads) == ["🏷️ Tag `bug` removed.", "🏷️ Tag `bug` added."]


async def test_the_same_delivery_handled_twice_says_it_once(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    db_session: AsyncSession,
) -> None:
    """The queue is at-least-once by design: a delivery whose status could not be written comes
    back when its lease runs out and is handled again from the top. Saying it twice would be
    worse than the silence this replaced, because a thread reading two identical lines invites
    the reader to look for two changes.

    The handler is called twice rather than the worker being made to replay, because a handled
    delivery is in a terminal state and expiring its lease does not bring it back. Driving the
    queue instead looked like this test and was not: nothing re-entered the announcer at all, and
    it passed on the row count alone.
    """
    threads = FakeThreadGateway()
    announcer = LabelLine(
        db_sessionmaker,
        threads,
        render=format_label_change,
        shut_again=KeepsThreadsShut(db_sessionmaker, threads),
    )
    handle = build_item_handler(
        build_item_sync(db_sessionmaker, threads, IssuePolicy()),
        parse_issue_event,
        announce=announcer,
    )
    await handle("opened", payloads.issue_event("opened"), 900_001)
    await asking_for_tag_lines(db_sessionmaker, threads)
    payload = labelled("labeled", "needs design")

    await handle("labeled", payload, 900_002)
    await handle("labeled", payload, 900_002)

    assert lines(threads) == ["🏷️ Tag `needs design` added."]
    held = await db_session.scalar(select(func.count()).select_from(MirroredNote))
    assert held == 1, "the claim that makes it say it once was not taken"


async def test_a_refused_post_gives_the_claim_back_so_the_retry_says_it(
    registered: Repository, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """A claim taken and not given back is worse than saying nothing: the retry reads it as
    already said and the line is lost for good, with the delivery reported handled."""
    threads = _RefusesTheFirstPost()
    announcer = LabelLine(
        db_sessionmaker,
        threads,
        render=format_label_change,
        shut_again=KeepsThreadsShut(db_sessionmaker, threads),
    )
    handle = build_item_handler(
        build_item_sync(db_sessionmaker, threads, IssuePolicy()),
        parse_issue_event,
        announce=announcer,
    )
    await handle("opened", payloads.issue_event("opened"), 900_001)
    await asking_for_tag_lines(db_sessionmaker, threads)
    payload = labelled("labeled", "needs design")

    with pytest.raises(DiscordGatewayError):
        await handle("labeled", payload, 900_002)
    assert lines(threads) == [], "it says nothing when the post was refused"

    await handle("labeled", payload, 900_002)

    assert lines(threads) == ["🏷️ Tag `needs design` added."], "the claim was never given back"


async def test_a_claim_that_cannot_be_given_back_is_said_loudly(
    registered: Repository,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both halves failing at once is rare and unrecoverable, so the one thing owed is a line
    saying which row to remove to have it said again."""
    threads = _RefusesTheFirstPost()
    announcer = LabelLine(
        _FailsToGiveItBack(db_sessionmaker),
        threads,
        render=format_label_change,
        shut_again=KeepsThreadsShut(db_sessionmaker, threads),
    )
    handle = build_item_handler(
        build_item_sync(db_sessionmaker, threads, IssuePolicy()),
        parse_issue_event,
        announce=announcer,
    )
    await handle("opened", payloads.issue_event("opened"), 900_001)
    await asking_for_tag_lines(db_sessionmaker, threads)

    with caplog.at_level(logging.ERROR), pytest.raises(DiscordGatewayError):
        await handle("labeled", labelled("labeled", "needs design"), 900_002)

    assert "mirrored_notes" in caplog.text, f"it went quiet about it: {caplog.text}"
    # The row to remove is half of it. Without the release's own error nobody can tell a
    # database that was down from a statement that was wrong.
    said = [
        r for r in caplog.records if r.levelno == logging.ERROR and "mirrored_notes" in r.message
    ]
    assert said and said[0].exc_info, "it named the row but not why it could not be given back"
    assert "the database went away" in caplog.text, f"the release's error was lost: {caplog.text}"


class _RefusesTheFirstPost(FakeThreadGateway):
    """Discord refusing the line while accepting everything before it, which is the ordinary
    shape of a bad moment: the block landed and the announcement did not."""

    def __init__(self) -> None:
        super().__init__()
        self._refusals = 1

    async def post(self, **kwargs) -> int:
        if self._refusals:
            self._refusals -= 1
            raise DiscordGatewayError("Discord refused to post the line")
        return await super().post(**kwargs)


class _FailsToGiveItBack(async_sessionmaker[AsyncSession]):
    """A sessionmaker that hands out working sessions until the claim is being released."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        # Bound to nothing: every session it hands out comes from the one it wraps.
        super().__init__()
        self._sessionmaker = sessionmaker
        # Two: the announcer reads what the block already showed before it claims anything, and
        # the read has to work or the line is never reached at all.
        self._left = 2

    def __call__(self, **local_kw: object) -> AsyncSession:
        if self._left:
            self._left -= 1
            return self._sessionmaker(**local_kw)
        raise RuntimeError("the database went away")


async def test_an_event_that_moves_no_label_says_nothing(
    registered: Repository, db_engine: AsyncEngine
) -> None:
    """An `edited` delivery carries the whole label list and names no move, so there is nothing
    to announce from it. Only `labeled` and `unlabeled` say which one went on or came off, and
    GitHub sends one of those per label rather than folding them into the delivery that opened
    the item."""
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container, threads)
        await post(
            client,
            "issues",
            payloads.issue_event("edited", labels=[{"name": "bug"}, {"name": "docs"}]),
            delivery="edit-1",
        )
        await container.worker.run_once()

    # The positive half. `lines(threads) == []` on its own is the answer to "nothing was
    # announced" and to "nothing ran", and a delivery that raised or was never handled gives
    # the same empty list as one that deliberately said nothing.
    assert await client.outcome_of("edit-1") == "processed", "the delivery never ran at all"
    assert "docs" in threads.metadata_of(threads.created[0].thread_id), (
        "the edit did not reach the block either, so the labels went nowhere to be announced from"
    )
    assert lines(threads) == []


async def test_the_block_is_still_written_on_the_same_delivery(
    registered: Repository, db_engine: AsyncEngine
) -> None:
    """The line is an announcement, not a replacement. Whoever reads the thread a week later
    scrolls to the block, and it has to be current."""
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container, threads)
        await post(client, "issues", labelled("labeled", "needs design"), delivery="tag-1")
        await container.worker.run_once()

    thread_id = threads.created[0].thread_id
    assert "needs design" in threads.metadata_of(thread_id), "the block did not keep up"
    assert lines(threads) == ["🏷️ Tag `needs design` added."]


async def test_a_status_label_is_not_announced_as_an_ordinary_tag(
    registered: Repository, db_engine: AsyncEngine
) -> None:
    """The five statuses live as labels on the repository and this bot writes them itself, so a
    `/status Done` and somebody tagging an issue `bug` arrive down the same webhook. Saying the same
    sentence about both buried the one that matters under the one that does not.

    Through the whole stack rather than against the renderer, because the classification happens
    where the delivery is read and the renderer test cannot tell whether that is wired.
    """
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container, threads)
        await post(client, "issues", labelled("labeled", "IN_REVIEW"), delivery="tag-1")
        await container.worker.run_once()

    assert lines(threads) == ["📋 **Status set:** `IN_REVIEW`"]


async def test_a_priority_the_repository_spells_its_own_way_is_still_read_as_one(
    registered: Repository, db_engine: AsyncEngine
) -> None:
    """Priority has been read off whatever spelling a repository already uses since MVP 2, so
    `urgent` is a priority coming off and not an ordinary tag. Named the way the repository
    wrote it rather than translated into ours, because the label on GitHub is what somebody
    looking for it will search for."""
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await with_a_thread(client, container, threads)
        await post(client, "issues", labelled("unlabeled", "urgent"), delivery="tag-1")
        await container.worker.run_once()

    assert lines(threads) == ["⚪ **Priority cleared:** `urgent`"]


async def test_a_thread_that_never_asked_for_tag_lines_hears_none(
    registered: Repository, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """Off until somebody asks, issue #163: an item can be tagged a dozen times in a minute, and
    the block above already lists every label it has.

    Nothing is claimed and nothing is recorded as shown, so a line that was never said cannot be
    mistaken later for one that was.
    """
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await post(client, "issues", payloads.issue_event("opened"), delivery="issue-1")
        await container.worker.run_once()
        await post(client, "issues", labelled("labeled", "needs design"), delivery="tag-1")
        await container.worker.run_once()

        assert await client.outcome_of("tag-1") == "processed", "the delivery never ran at all"

    assert "needs design" in threads.metadata_of(threads.created[0].thread_id)
    assert lines(threads) == []
    assert await db_session.scalar(select(func.count()).select_from(MirroredNote)) == 0
    assert await db_session.scalar(select(TrackedItem.shown_labels)) == ["bug"]


async def test_a_label_that_came_off_unsaid_is_said_when_it_goes_back_on_later(
    registered: Repository, db_engine: AsyncEngine
) -> None:
    """`bug` was in the opening block and came off before anybody asked for tag lines. Going back
    on after they did is news, and must not be taken for the opening block's own `labeled`
    delivery, which is all the shown set is there to catch. Found reviewing issue #163."""
    threads = FakeThreadGateway()
    container = build_stack(db_engine, threads=threads)
    client = build_http_client(container)

    async with client:
        await post(client, "issues", payloads.issue_event("opened"), delivery="issue-1")
        await container.worker.run_once()
        await post(client, "issues", labelled("unlabeled", "bug"), delivery="tag-1")
        await container.worker.run_once()
        await asking_for_tag_lines(container.sessionmaker, threads)
        await post(client, "issues", labelled("labeled", "bug"), delivery="tag-2")
        await container.worker.run_once()

    assert lines(threads) == ["🏷️ Tag `bug` added."]


async def test_a_superseded_delivery_is_still_said_in_a_thread_that_asked(
    registered: Repository, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """A label going on is a fact about the delivery, so it is said even where the sync turned the
    delivery away. Which means a superseded delivery has to know what the thread asked for as well
    as a current one does, or the line would go unsaid in exactly the thread that wanted it.
    """
    threads = FakeThreadGateway()
    handle = build_item_handler(
        build_item_sync(db_sessionmaker, threads, IssuePolicy()),
        parse_issue_event,
        announce=LabelLine(
            db_sessionmaker,
            threads,
            render=format_label_change,
            shut_again=KeepsThreadsShut(db_sessionmaker, threads),
        ),
    )
    await handle("opened", payloads.issue_event("opened"), 900_001)
    await asking_for_tag_lines(db_sessionmaker, threads)
    await handle(
        "edited", payloads.issue_event("edited", updated_at="2026-08-11T11:00:00Z"), 900_003
    )

    outcome = await handle("labeled", labelled("labeled", "needs design"), 900_002)

    assert outcome is WebhookOutcome.IGNORED, "the delivery was not superseded"
    assert lines(threads) == ["🏷️ Tag `needs design` added."]


async def test_a_superseded_line_refused_while_the_bot_was_out_is_kept_for_its_retry(
    registered: Repository, db_sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    """An admin removes the bot and puts it back, and a delivery the item has moved on from comes
    round again in the window.

    The sync turns it away without asking Discord anything, so the line's own post is the first
    thing to meet the absence. Discord answers it as a missing permission, which is permanent, and
    nothing sends a label line again, so it has to be told apart from one or the line is lost.
    """
    threads = FakeThreadGateway()
    handle = build_item_handler(
        build_item_sync(db_sessionmaker, threads, IssuePolicy()),
        parse_issue_event,
        announce=LabelLine(
            db_sessionmaker,
            threads,
            render=format_label_change,
            shut_again=KeepsThreadsShut(db_sessionmaker, threads),
        ),
    )
    await handle("opened", payloads.issue_event("opened"), 900_001)
    await asking_for_tag_lines(db_sessionmaker, threads)
    await handle(
        "edited", payloads.issue_event("edited", updated_at="2026-08-11T11:00:00Z"), 900_003
    )
    payload = labelled("labeled", "needs design")
    threads.removed_from.add(registered.discord_guild_id)
    threads.post_error = DiscordPermissionError("Missing Access")

    with pytest.raises(DiscordGatewayError) as refused:
        await handle("labeled", payload, 900_002)
    assert not isinstance(refused.value, PermanentError), "a few minutes out lost the line for good"

    threads.removed_from.clear()
    threads.post_error = None
    await handle("labeled", payload, 900_002)

    assert lines(threads) == ["🏷️ Tag `needs design` added."], "the claim was never given back"
