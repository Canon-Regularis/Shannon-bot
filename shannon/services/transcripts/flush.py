"""Deciding when a captured conversation is worth publishing, and publishing it.

A long-lived task beside the delivery worker, not a user of the delivery queue: that queue is the
one table an operator reads to see what GitHub actually sent.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon import metrics
from shannon.db.stores.conversations import ConversationStore, PendingBatch
from shannon.db.stores.logged_messages import LoggedMessageStore, mentioned_in
from shannon.db.stores.user_links import UserLinkStore
from shannon.discord_bot.panels import Panel
from shannon.discord_bot.threads import PostsToThread
from shannon.domain.errors import ShannonError
from shannon.github.errors import (
    GitHubRateLimitError,
    GitHubRefusedError,
    GitHubUnavailableError,
)
from shannon.metrics import Work
from shannon.services.locating import locate_item
from shannon.services.retrying import cause_of
from shannon.services.stopping import StopSignal
from shannon.services.transcripts.lines import Tagged, TranscriptLine
from shannon.services.transcripts.publish import TranscriptPublisher

logger = logging.getLogger(__name__)

# How long a conversation may run before it is published whatever else is true. Without it a
# thread trickling a message inside each quiet gap never goes quiet and waits for the line count.
LONGEST_A_LINE_WAITS = timedelta(minutes=10)

# How many lines are enough to publish on. A trigger rather than a cap: the claim takes whatever
# is waiting, so a tick that finds more than this carries more than this, and `fit_body` is what
# stands behind that rather than this number.
MOST_LINES = 40

# And the same in characters. Counted raw, on what people typed, while the limit it is keeping
# clear of is on the rendered body, so the two are not the same number and the gap is the
# transcript's own markup: 458 characters of frame once, then 27 a message.
#
# Measured against issue #131's format, 40000 raw characters render to between 41.6k and 55k
# depending on how many messages they are split across, so the margin under GitHub's 65536 is
# real at any shape. `fit_body` is the backstop beneath that, and it now keeps room for the
# frame, so a transcript too long to fit loses messages rather than the tag closing the fold.
BODY_BUDGET = 40000

# How long a claim is believed before it is taken to belong to a process that died holding it.
# Also the retry cadence after a failure, because a failed flush keeps its claim.
FLUSH_RETRY_AFTER = timedelta(minutes=5)

# How many failures in a row before a batch is given up on, counting only those that point at the
# batch: GitHub answering and not taking this body. At the cadence above that is at least 25
# minutes of the same answer, which is the batch and not a passing fault.
#
# GitHub being down or rate limiting says nothing about the body, so it is not counted here
# (#324). Such a batch is held for as long as the delivery queue holds a delivery, the flusher's
# `held_through_outage`, measured from the oldest message waiting or from when this process
# started, whichever is later. Never for less than these attempts take at the cadence above, so a
# short queue window cannot drop an outage within minutes.
MOST_ATTEMPTS = 6

GAVE_UP = (
    "**This conversation could not be published to GitHub.** {reason}\n"
    "The {count} messages waiting to go out have been dropped. Logging is still on."
)


@dataclass(frozen=True, slots=True)
class _Claim:
    """The batch a pass holds: the claim it took it under, and how far along the rows it reaches.

    The flush id travels with the batch so the pass lets go of, and counts failures against, only
    the claim it took (#268). Another pass may have taken the conversation over meanwhile.
    """

    flush_id: str
    through: int


def should_flush(
    *,
    count: int,
    characters: int,
    oldest: datetime,
    newest: datetime,
    stopped: bool,
    now: datetime,
    quiet_gap: timedelta,
) -> bool:
    """Whether what is waiting is worth a comment yet."""
    if count == 0:
        return False
    if stopped:
        return True
    if count >= MOST_LINES:
        return True
    if characters >= BODY_BUDGET:
        return True
    if now - oldest >= LONGEST_A_LINE_WAITS:
        return True
    return now - newest >= quiet_gap


class TranscriptFlusher:
    """Publishes what has been captured, once it is worth publishing."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        publisher: TranscriptPublisher,
        threads: PostsToThread,
        *,
        quiet_gap: timedelta,
        tick: timedelta,
        held_through_outage: timedelta,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessionmaker = sessionmaker
        self._publisher = publisher
        self._threads = threads
        self._quiet_gap = quiet_gap
        self._tick = tick
        self._held_through_outage = max(held_through_outage, MOST_ATTEMPTS * FLUSH_RETRY_AFTER)
        self._now = now
        # Where the outage window starts for anything that waited out this process being down: a
        # restart gives it the whole window again. A delivery's attempts are counted, not timed,
        # so downtime does not use them up either.
        self._up_since = now()
        self._stop = StopSignal()

    def stop(self) -> None:
        self._stop.stop()

    async def run_forever(self) -> None:
        """Publish what is ready until asked to stop.

        A failure is logged and waited out rather than ending the loop: a flusher that dies takes
        transcripts with it until a restart, and nothing else would say so.
        """
        while not self._stop.requested:
            try:
                await self.flush_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("could not publish transcripts, carrying on")
            await self._stop.sleep(self._tick.total_seconds())

    async def flush_once(self) -> None:
        """One pass over every conversation with something waiting."""
        async with self._sessionmaker() as session, session.begin():
            # A claim whose batch was deleted in Discord leaves a conversation `pending`
            # cannot see, because it has no rows to join against. Cleared first, so the next
            # thing said in that thread does not wait out the retry window.
            await ConversationStore(session).release_empty_claims()
        async with self._sessionmaker() as session:
            waiting = await ConversationStore(session).pending()
        # Checked before each conversation, the way the worker hands back what it has not started.
        # One not yet started holds no claim, so the next process takes it at once. Claimed after
        # the stop, it is cut off mid-POST when the grace runs out, then held back and posted twice.
        for batch in waiting:
            if self._stop.requested:
                return
            try:
                await self._one(batch)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "could not publish the transcript for conversation %s, carrying on",
                    batch.conversation_id,
                )

    async def _one(self, batch: PendingBatch) -> None:
        now = self._now()
        if batch.flush_id is not None:
            claim = await self._take_over(batch, now)
        else:
            claim = await self._take(batch, now)
        if claim is None:
            return
        await self._publish(batch, claim)

    async def _take_over(self, batch: PendingBatch, now: datetime) -> _Claim | None:
        """Pick up a claim whose holder is gone; the batch finished is the one it claimed.

        Anything said since waits for the next pass and its own decision.
        """
        held, started, through = batch.flush_id, batch.flush_started_at, batch.flush_through_id
        if held is None or started is None or through is None:
            return None
        if now - started < FLUSH_RETRY_AFTER:
            return None
        claim = _Claim(flush_id=uuid4().hex, through=through)
        async with self._sessionmaker() as session, session.begin():
            seized = await ConversationStore(session).seize(
                batch.conversation_id, flush_id=claim.flush_id, held=held, now=now
            )
        if not seized:
            return None
        logger.info(
            "conversation %s had a flush nobody finished, taking it on", batch.conversation_id
        )
        return claim

    async def _take(self, batch: PendingBatch, now: datetime) -> _Claim | None:
        ready = should_flush(
            count=batch.count,
            characters=batch.characters,
            oldest=batch.oldest,
            newest=batch.newest,
            stopped=batch.stopped,
            now=now,
            quiet_gap=self._quiet_gap,
        )
        if not ready:
            return None
        claim = _Claim(flush_id=uuid4().hex, through=batch.through_id)
        async with self._sessionmaker() as session, session.begin():
            claimed = await ConversationStore(session).claim(
                batch.conversation_id, flush_id=claim.flush_id, through_id=claim.through, now=now
            )
        return claim if claimed else None

    async def _publish(self, batch: PendingBatch, claim: _Claim) -> None:
        # By the item's id, not the conversation's thread: a relocation moves the item to a new
        # thread, and what was said in the old one is still the item's to publish.
        found = await locate_item(self._sessionmaker, batch.tracked_item_id)
        if found is None:
            # The item was deleted after this pass claimed the batch, so nothing will ever make
            # it sendable. Dropped rather than held.
            logger.info(
                "conversation %s has no item any more, dropping what it was holding",
                batch.conversation_id,
            )
            await self._drop(batch, claim)
            return

        lines, read = await self._lines(found.guild_id, batch.conversation_id, claim.through)
        if not lines:
            # Everything claimed was deleted in Discord before it went out: what the delete
            # handler exists to produce.
            await self._done(batch, claim, read)
            return

        refused: ShannonError | None = None
        try:
            await self._publisher.publish(found, lines, thread_id=batch.discord_thread_id)
        except ShannonError as error:
            refused = error
        if refused is None:
            await self._done(batch, claim, read)
            return
        # Out here, so that a failure while dealing with it is not chained to it: a traceback would
        # then print GitHub's words, which `_why` keeps out of the log (#216).
        await self._failed(batch, claim, refused, read=read)

    async def _lines(
        self, guild_id: int, conversation_id: int, through: int
    ) -> tuple[Sequence[TranscriptLine], Sequence[int]]:
        """The claimed messages, with the GitHub account `/link` knows each named person by.

        Also the ids of the rows read, which are the rows the batch may delete.

        One query for every login the batch needs: a lookup per line would run to hundreds for a
        forty-line batch of authors and everyone they tagged. An author renders as a link and
        somebody tagged as a mention, because being recorded as having spoken is not a request to
        be notified.
        """
        async with self._sessionmaker() as session:
            held = await LoggedMessageStore(session).through(conversation_id, through)
            tagged = [mentioned_in(message) for message in held]
            wanted = {message.discord_author_id for message in held}
            wanted.update(person for named in tagged for person in named)
            logins = await UserLinkStore(session).logins_for(
                guild_id=guild_id, discord_user_ids=wanted
            )
            lines = [
                TranscriptLine(
                    author_display_name=message.author_display_name,
                    said_at=message.said_at,
                    content=message.content,
                    login=logins.get(message.discord_author_id),
                    tagged={
                        person: Tagged(display_name=name, login=logins.get(person))
                        for person, name in named.items()
                    },
                )
                for message, named in zip(held, tagged, strict=True)
            ]
            return lines, [message.id for message in held]

    async def _done(self, batch: PendingBatch, claim: _Claim, read: Sequence[int]) -> None:
        """Delete the rows this pass read and let the claim go, in one transaction.

        For a batch that went out, one that read as empty, and one given up on (`_failed`).

        A process that dies between the comment landing on GitHub and this running leaves the rows
        and the claim, so the batch publishes twice once the claim reads as abandoned. Deliberate:
        a duplicate comment can be deleted, a silently missing chunk cannot be noticed.

        The rows go even when the claim has been taken over meanwhile, and only the release is
        held to it (#268). They are the rows this pass read: for a batch that went out they have
        been posted, and kept they would only be posted a second time; for one given up on the
        thread is told they were dropped, and kept they would be published after all.

        By the ids read, not everything up to `claim.through`. An id is taken at insert and seen at
        commit, so a capture can commit a row below `through` after the read. That row was never
        in the body, nor counted in a give-up notice, and it waits for the next batch (#273, #309).
        """
        async with self._sessionmaker() as session, session.begin():
            await LoggedMessageStore(session).delete(batch.conversation_id, read)
            await ConversationStore(session).release(batch.conversation_id, flush_id=claim.flush_id)

    async def _drop(self, batch: PendingBatch, claim: _Claim) -> None:
        """Delete everything the claim reaches and let it go, for a batch that will never go out.

        Up to `claim.through`, because there is no read to go by: a batch whose item is gone is
        dropped before it is read. A batch given up on goes by what it read instead (`_done`).
        """
        async with self._sessionmaker() as session, session.begin():
            await LoggedMessageStore(session).delete_through(batch.conversation_id, claim.through)
            await ConversationStore(session).release(batch.conversation_id, flush_id=claim.flush_id)

    async def _failed(
        self, batch: PendingBatch, claim: _Claim, error: ShannonError, *, read: Sequence[int]
    ) -> None:
        """Count the failure, and give up on the batch once there have been enough of them.

        The claim is kept, so the retry waits out `FLUSH_RETRY_AFTER` rather than the next tick.

        GitHub being down or rate limiting is not counted (#324). The batch is held through it
        for as long as a delivery would be, from the oldest message waiting or this process
        starting, whichever is later, and only then given up on, with the same notice.

        `read` is the rows this pass read, and giving up deletes those and counts those, not
        `batch.count` and not everything up to `claim.through`. What was said after the claim was
        taken, and a row below it that committed after the read (#309), are kept for the next
        batch, which starts with no failures.
        """
        outage = _is_outage(error)
        async with self._sessionmaker() as session, session.begin():
            failures = await ConversationStore(session).note_failure(
                batch.conversation_id, flush_id=claim.flush_id, counted=not outage
            )
        if failures is None:
            # The claim is no longer this pass's (#268): taken over while it waited on GitHub,
            # or cleared because its whole batch was deleted. Retrying or giving up is for
            # whoever holds the conversation next, on their own count.
            logger.info(
                "could not publish the transcript for conversation %s, and the claim is no longer "
                "this pass's (taken over, or its batch was deleted): %s",
                batch.conversation_id,
                _why(error),
            )
            return
        held_since = max(batch.oldest, self._up_since)
        held_too_long = outage and self._now() - held_since >= self._held_through_outage
        if outage:
            logger.warning(
                "could not publish the transcript for conversation %s (GitHub unavailable; "
                "held since %s, given up after %s): %s",
                batch.conversation_id,
                held_since.isoformat(),
                self._held_through_outage,
                _why(error),
            )
        else:
            logger.warning(
                "could not publish the transcript for conversation %s (%s of %s): %s",
                batch.conversation_id,
                failures,
                MOST_ATTEMPTS,
                _why(error),
            )
        if failures < MOST_ATTEMPTS and not held_too_long:
            metrics.recorder.retry(Work.TRANSCRIPT, cause_of(error))
            return

        # The people whose words were captured are the only ones who will see that they were
        # not published.
        await self._done(batch, claim, read)
        with_reason = GAVE_UP.format(reason=error.message, count=len(read))
        try:
            await self._threads.post(
                thread_id=batch.discord_thread_id, panel=Panel.of_text(with_reason)
            )
        except Exception:
            logger.warning(
                "could not say in thread %s that a transcript was dropped",
                batch.discord_thread_id,
                exc_info=True,
            )


def _why(error: ShannonError) -> str:
    """The failure as the log may have it. Issue #216.

    GitHub's own words about a refusal answer a request whose body was the transcript, so they are
    left out of the log. The thread is told them, and everybody there has read the words already.
    """
    if isinstance(error, GitHubRefusedError):
        return "GitHub refused it, for the reason the thread is given if it is dropped"
    return error.logged


def _is_outage(error: ShannonError) -> bool:
    """Whether a failure is GitHub's rather than the batch's: a 5xx, no answer, or a rate limit.

    Everything else points at the batch or the repository and counts towards `MOST_ATTEMPTS`: a
    refusal, a 404, a token GitHub will not take, and any other answer the transport has no name
    for, such as a 410 from a repository whose issues were turned off.
    """
    if isinstance(error, GitHubRateLimitError):
        return True
    return isinstance(error, GitHubUnavailableError) and (
        error.status is None or error.status >= 500
    )
