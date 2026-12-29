"""Which thread an item is in, and which item a thread is.

Item to thread is `in_its_thread`, asked when GitHub reports something about an item: by the note
mirror, the check announcer, the approval round-up and the line about a dismissed review. The first
three each had a copy of the same two reads and the same two log lines, differing only in the noun
they used for what had arrived. One copy here is what the next caller reuses, rather than writing
another.

Thread to item is `locate`, asked first by every command run inside a thread: the workflow
commands, the people commands, `/regenerate` and the conversation log. It belongs to no single
service, so it is not kept in any one of them. `locate_item` gives the same answer from the
item's id, for the transcript flusher, whose conversation can outlive the thread it began in.

What is NOT here is anything a caller does with the answer. The note mirror goes on to resolve
the mentions in a body and the others do not; that part stays where it is, because sharing it
would mean a parameter for each caller's half of it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.models import Repository, TrackedItem
from shannon.db.stores.repositories import RepositoryStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.domain.board import board_owner
from shannon.domain.enums import ObjectType, Priority, Status
from shannon.domain.errors import ItemNotReadyError, RepositoryMismatchError, ShannonError
from shannon.domain.models import RepositorySnapshot
from shannon.domain.tracking import Tracking

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ItemInThread:
    """A tracked item with somewhere to post about it, and the server that somewhere is in."""

    tracked_item_id: int
    thread_id: int
    guild_id: int
    # Which lines that somewhere asked for, issue #163. Read off the row already in hand, so every
    # caller can obey its thread without a query of its own.
    tracking: Tracking


async def in_its_thread(
    session: AsyncSession,
    *,
    repository: RepositorySnapshot,
    number: int,
    object_type: ObjectType,
    about: str,
) -> ItemInThread | None:
    """Where to post about this item, or None where there is nowhere and never will be.

    Two answers and a third that is neither. A repository no guild registered and an item this
    server does not track are both final: nothing later makes them true, so the delivery is
    finished rather than retried, and the log line is the only place anybody sees that a
    registered repository is sending events about items nobody is watching.

    An item that IS tracked and has no thread yet is the third, and it raises rather than
    answering None. A check suite can finish while the `opened` delivery that builds the thread is
    still behind a Discord outage, and nothing revisits a delivery that reported nothing to do —
    so the only way that item is ever mirrored is if this one comes round again.

    By number rather than by id, which is not a convenience: a pull request reports its ISSUE id
    in comment payloads, and that never matches the pull request id stored against the item.

    `about` names what arrived, for the log alone. Takes a session rather than a sessionmaker, so
    a caller already inside one is not made to open a second; everything here is a read.
    """
    found = await RepositoryStore(session).get_by_github_id(repository.github_repo_id)
    if found is None:
        logger.info(
            "%s arrived for %s, which is not registered to any guild", about, repository.full_name
        )
        return None

    item = await TrackedItemStore(session).get_by_number(
        repository_id=found.id, number=number, object_type=object_type
    )
    if item is None:
        logger.info(
            "%s on %s#%s is not tracked here, ignoring", about, repository.full_name, number
        )
        return None

    if item.discord_thread_id is None:
        raise ItemNotReadyError(f"{repository.full_name}#{number} has no thread yet")

    return ItemInThread(
        tracked_item_id=item.id,
        thread_id=item.discord_thread_id,
        guild_id=found.discord_guild_id,
        tracking=Tracking.of(item.tracking),
    )


class NotAnItemThreadError(ShannonError):
    """The command was run somewhere that is not a tracked item's thread."""


@dataclass(frozen=True, slots=True)
class BoardCard:
    """Where an item's card is, for writing its column back.

    All three or none: a card id addresses nothing without the board it is on, and a board
    addresses nothing without an owner. Held together so that whether this can be written
    is one question rather than three that could be asked apart.
    """

    owner: str
    project_number: int
    card_id: int


async def locate(sessionmaker: async_sessionmaker[AsyncSession], thread_id: int) -> FoundItem:
    """Which item a thread is, as plain values out of the session.

    A function rather than a method, because it is the one question every command run INSIDE a
    thread has to ask first and it belongs to no single service. The workflow commands ask it to
    decide what to relabel; `/regenerate` asks it to decide what to redraw.

    The repository is fetched rather than read off `item.repository`: that is a lazy
    relationship, and an async session cannot load one on attribute access.
    """
    async with sessionmaker() as session:
        found = await _found(session, await TrackedItemStore(session).get_by_thread(thread_id))
    if found is None:
        raise NotAnItemThreadError(
            "Run this inside the thread of a pull request or issue this bot is tracking."
        )
    return found


async def locate_item(
    sessionmaker: async_sessionmaker[AsyncSession], tracked_item_id: int
) -> FoundItem | None:
    """The item behind an id, or None where it has been deleted.

    For a caller that kept the item's id, not the thread it was in. A relocation moves the item
    to a new thread, so a thread asked about afterwards matches nothing, while the id does.
    """
    async with sessionmaker() as session:
        return await _found(session, await TrackedItemStore(session).get_by_id(tracked_item_id))


async def _found(session: AsyncSession, item: TrackedItem | None) -> FoundItem | None:
    repository = (
        await RepositoryStore(session).get_by_id(item.repository_id) if item is not None else None
    )
    if item is None or repository is None:
        return None
    return FoundItem.of(item, repository)


@dataclass(frozen=True, slots=True)
class FoundItem:
    """The item a thread belongs to, as plain values out of its session."""

    tracked_item_id: int
    object_type: ObjectType
    full_name: str
    # What the repository actually is. The name is only what GitHub called it when something
    # last told us, and GitHub frees a name the moment a repository is renamed or deleted.
    github_repo_id: int
    number: int
    # What the item lock is keyed on, and the only id that is the item's own:
    # the number is unique per repository and this is unique across GitHub.
    github_object_id: int
    # The server the thread is in, for telling a refusal from a bot that has been removed
    # apart from a permission it was never given. Discord answers both the same way.
    guild_id: int
    status: Status
    priority: Priority
    # Where this item's board card is, or None where no board is linked to the
    # repository or no poll has yet paired the two.
    card: BoardCard | None = None
    # The column the card was last seen in, in the BOARD's own spelling, or None where no
    # poll or write has recorded one. Kept beside `status` rather than derived from it
    # because a board may have two columns reading as one status, and which of them a card
    # actually sits in is what decides whether the next move skips anything.
    column: str | None = None

    @property
    def owner(self) -> str:
        return self.full_name.split("/", 1)[0]

    @property
    def name(self) -> str:
        return self.full_name.split("/", 1)[1]

    @classmethod
    def of(cls, item: TrackedItem, repository: Repository) -> FoundItem:
        return cls(
            tracked_item_id=item.id,
            object_type=item.github_object_type,
            full_name=repository.repo_name,
            github_repo_id=repository.github_repo_id,
            number=item.github_object_number,
            github_object_id=item.github_object_id,
            guild_id=repository.discord_guild_id,
            status=item.status,
            priority=item.priority,
            column=item.project_column,
            card=(
                BoardCard(
                    # Never empty, and the resolver says why: an empty owner sends the write
                    # out with no credential at all.
                    owner=board_owner(
                        project_owner=repository.project_owner,
                        repo_name=repository.repo_name,
                    ),
                    project_number=number,
                    card_id=card_id,
                )
                if (number := repository.project_number) is not None
                and (card_id := item.project_item_id) is not None
                else None
            ),
        )

    def refuse_a_different_repository(self, fetched_repo_id: int) -> None:
        """Refuse an answer that came from somebody else's repository.

        The fetch addresses GitHub by the stored `owner/name`, and GitHub frees a name the moment
        a repository is renamed, transferred or deleted; for one renamed away, no webhook ever
        arrives to correct the stored name. Unchecked, a write puts a reviewer on a stranger's
        pull request, and a sync resolves the snapshot by its own repository id and rewrites a
        thread in whichever server registered that name now.
        """
        if fetched_repo_id != self.github_repo_id:
            raise RepositoryMismatchError(renamed_away(self.full_name))


def renamed_away(full_name: str) -> str:
    """The refusal for a stored name that now belongs to another repository, with its remedy."""
    return (
        f"{full_name} is not the repository this server registered any more. "
        "It has been renamed or replaced on GitHub, and somebody else holds that name now. "
        "Register the repository again under its current name."
    )
