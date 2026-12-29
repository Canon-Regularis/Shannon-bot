"""Announcing what landed on a pull request when somebody pushes.

The announcer that reads GitHub the most: up to twelve calls on a push, each one a way to fail
for a reason outside this process. It runs last in the chain for that reason.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.discord_bot.panels import Panel
from shannon.domain.json import JsonObject
from shannon.domain.models import (
    Actor,
    Commit,
    CommitRef,
    ForcePush,
    PullRequestSnapshot,
    RepositorySnapshot,
)
from shannon.domain.tracking import TrackedEvent
from shannon.github import mapping
from shannon.github.client import ReadsCommits
from shannon.services.sync.announcements import Arrival, ClaimedLine, PostsAndKnowsItsServers
from shannon.services.sync.shutting import KeepsThreadsShut

logger = logging.getLogger(__name__)

# How many commits one push is allowed to say out loud. The worker gives a delivery sixty
# seconds, and this is ten GitHub reads plus ten Discord posts on top of the sync that ran first
# and the one or two compares that say what was pushed.
COMMITS_PER_PUSH = 10

PUSHED = "synchronize"

# GitHub's compare statuses for a head that is no longer a descendant of the base. `behind` is
# the one that matters most: a `reset --hard HEAD~3 && push --force` leaves nothing ahead and
# `total_commits` at zero.
REWRITTEN = frozenset({"behind", "diverged"})

# The only status worth reading commits off. `identical` is a no-op force push of the same tree.
AHEAD = "ahead"

# Git's null ref: forty zeros mean there was nothing there. It cannot happen on a pull request,
# whose branch existed before the push, but the value is read off a payload.
_NOTHING = "0" * 40

Renderer = Callable[[Commit], Panel]
PushRenderer = Callable[[ForcePush], Panel]
CountRenderer = Callable[[int], Panel]


class CommitLine:
    """Posts a message per commit into a pull request's thread when somebody pushes.

    A push payload carries the two ends of the range and nothing else, so everything a reader
    sees here is fetched. Notes are keyed on the commit's SHA rather than the delivery, so a
    retry after a partial batch says the commits that did not land.

    Merging the base in announces none of the base's commits, issue #350: the base is asked what
    the pull request has that it does not. Merging any other branch in announces the pusher's own
    commits on it, in this thread as in the thread of any other pull request that has them.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        threads: PostsAndKnowsItsServers,
        github: ReadsCommits,
        *,
        render: Renderer,
        rewritten: PushRenderer,
        left: CountRenderer,
        shut_again: KeepsThreadsShut,
    ) -> None:
        self._line = ClaimedLine(sessionmaker, threads, shut_again)
        self._github = github
        self._render = render
        self._rewritten = rewritten
        self._left = left

    async def say(self, arrival: Arrival) -> None:
        """Announce what this push did.

        Each commit is read, claimed and posted before the next one is started, so a batch
        cancelled on the worker's deadline keeps everything it got through.
        """
        if arrival.action != PUSHED:
            return

        if not arrival.tracking.wants(TrackedEvent.COMMITS):
            # Issue #163, and off unless the thread asked: a branch pushed to all afternoon
            # buries the conversation it belongs to. Before the first GitHub read, so a push
            # nobody asked to hear about costs no calls at all.
            logger.info(
                "the thread of tracked item %s has commits off, so the push goes unsaid",
                arrival.tracked_item_id,
            )
            return

        ends = _ends(arrival.payload)
        if ends is None:
            logger.warning(
                "a push on tracked item %s carried no usable range, so nothing is said about it",
                arrival.tracked_item_id,
            )
            return

        repository = arrival.snapshot.repository
        pushed_by = mapping.actor(arrival.payload.get("sender"))
        compared = await self._github.compare_commits(repository.owner, repository.name, *ends)
        if compared is None:
            logger.info(
                "GitHub had no compare for the push on tracked item %s", arrival.tracked_item_id
            )
            return

        if compared.status in REWRITTEN:
            # Once, about the rewrite rather than its commits: every commit on a rebased branch
            # has a new SHA and would otherwise be announced as new work. Keyed on the delivery,
            # so two force pushes in a row say two things. Named by both heads since issue #186,
            # the way GitHub's own timeline names a force push.
            before, after = ends
            pushed = ForcePush(repository=repository, pusher=pushed_by, before=before, after=after)
            await self._line.say_once(
                tracked_item_id=arrival.tracked_item_id,
                thread_id=arrival.thread_id,
                guild_id=arrival.guild_id,
                note_key=f"force-push:{arrival.arrived}",
                panel=self._rewritten(pushed),
            )
            return

        if compared.status != AHEAD:
            logger.info(
                "the push on tracked item %s left the branch %s, so there is nothing to say",
                arrival.tracked_item_id,
                compared.status,
            )
            return

        theirs = [
            commit for commit in compared.commits if _is_the_pushers_own_work(commit, pushed_by)
        ]
        # A compare stops at 250 commits while `total_commits` keeps counting. The rows GitHub
        # leaves out are the oldest, so the footnote's "earlier" is true of them.
        unlisted = max(compared.total - len(compared.commits), 0)
        if unlisted or (theirs and any(commit.merge for commit in compared.commits)):
            # Only a merge can bring in what the base has, and a list that was cut may hide one.
            new = await self._new_to_the_pull_request(arrival, *ends)
            if new is not None:
                theirs = [commit for commit in new if _is_the_pushers_own_work(commit, pushed_by)]
                unlisted = 0
        # The newest, not the first. A compare lists at most the newest 250 commits, oldest first,
        # so the end of the list is the head. A long branch catching up puts other people's older
        # commits at the front.
        wanted = theirs[-COMMITS_PER_PUSH:]

        said = 0
        for commit in wanted:
            if await self._say_one(arrival, repository, commit):
                said += 1

        await self._say_what_was_left(arrival, len(theirs) - said + unlisted)

    async def _new_to_the_pull_request(
        self, arrival: Arrival, before: str, after: str
    ) -> list[CommitRef] | None:
        """What this push added that the base does not have, oldest first. Issue #350.

        Read off the pull request's own commits rather than by keeping the push's to them: a push
        that merges a busy base has more commits than GitHub lists, and the pusher's older ones
        are among those it leaves out.

        None where the base cannot tell, and every commit of the push counts as it did before:
        its branch is gone, GitHub did not list all the pull request has, or the base holds the
        head already because the pull request was merged before this delivery was handled.
        """
        snapshot = arrival.snapshot
        if not isinstance(snapshot, PullRequestSnapshot) or not snapshot.base_ref:
            return None
        repository = snapshot.repository
        ours = await self._github.compare_commits(
            repository.owner, repository.name, snapshot.base_ref, after
        )
        if ours is None or not ours.commits or ours.total > len(ours.commits):
            logger.info(
                "the base of tracked item %s cannot say which commits of a push are new, so all "
                "of them count",
                arrival.tracked_item_id,
            )
            return None
        had = _under(before, ours.commits)
        return [commit for commit in ours.commits if commit.sha not in had]

    async def _say_one(
        self, arrival: Arrival, repository: RepositorySnapshot, ref: CommitRef
    ) -> bool:
        """One commit, read and posted, or False for one GitHub could not be read.

        The numbers are a call each because the commit rows inside a compare carry no `stats`
        block. A commit that has gone between the compare and this read was rewritten away, and
        is skipped rather than failing the whole delivery.
        """
        stats = await self._github.commit_stats(repository.owner, repository.name, ref.sha)
        if stats is None:
            logger.info("GitHub had no numbers for %s, so it is not announced", ref.sha)
            return False

        commit = Commit(
            repository=repository,
            sha=ref.sha,
            message=ref.message,
            author=ref.author,
            stats=stats,
        )
        await self._line.say_once(
            tracked_item_id=arrival.tracked_item_id,
            thread_id=arrival.thread_id,
            guild_id=arrival.guild_id,
            note_key=commit.note_key,
            panel=self._render(commit),
        )
        return True

    async def _say_what_was_left(self, arrival: Arrival, left: int) -> None:
        """A footnote counting the commits this would have announced and did not.

        Not GitHub's total less what was said: pulling main in brings dozens of other people's
        commits that were never going to be announced.
        """
        if left <= 0:
            return

        # One count, without saying whether the cap, a merge or a failed read left them out.
        await self._line.say_once(
            tracked_item_id=arrival.tracked_item_id,
            thread_id=arrival.thread_id,
            guild_id=arrival.guild_id,
            note_key=f"commits-left:{arrival.arrived}",
            panel=self._left(left),
        )


def _ends(payload: JsonObject) -> tuple[str, str] | None:
    before, after = payload.get("before"), payload.get("after")
    if (
        isinstance(before, str)
        and isinstance(after, str)
        and before
        and after
        and _NOTHING not in (before, after)
    ):
        return before, after
    return None


def _under(sha: str, commits: Sequence[CommitRef]) -> set[str]:
    """The commits of this list that `sha` was built on, itself included.

    The list is everything one branch has and another does not, so whatever lies between two
    commits on it is on it too, and stopping where it ends misses nothing.
    """
    parents = {commit.sha: commit.parents for commit in commits}
    found: set[str] = set()
    left = [sha]
    while left:
        here = left.pop()
        if here in parents and here not in found:
            found.add(here)
            left.extend(parents[here])
    return found


def _is_the_pushers_own_work(commit: CommitRef, pushed_by: Actor | None) -> bool:
    """Whether this commit is the pusher's own work, and so worth announcing.

    A merge is dropped: it carries somebody else's whole branch behind it, and a pull request
    kept up to date with main would post one every time. A commit whose author has no GitHub
    account is kept, because the account is null whenever a git address is not registered to a
    profile and dropping those would swallow somebody's commits silently.
    """
    if commit.merge:
        return False
    if commit.author is None or pushed_by is None:
        return True
    return commit.author.login.casefold() == pushed_by.login.casefold()
