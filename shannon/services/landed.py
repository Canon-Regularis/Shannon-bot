"""Which commits on a pull request already landed with a layer below it. Issue #349.

`#9` is stacked on `#7`. Squash merged or rebase merged, `#7` puts new commits on `main` and not its
own, and GitHub moves `#9` there. `#7`'s commits are then on `#9`'s list, because `main` does not
have them, though nobody has anything left to do about them on `#9`. Its authors were rung for every
CI result and every review asking for changes until `#9` was rebased.

GitHub cannot be asked for the difference: it compares by SHA, so any list it gives of `#9` against
`main` holds those commits too. What `#7` was made of is on `#7`'s own list, which still names its
commits after the merge, and that `#7` was below `#9` is on the rows.

One rule for both that ask, so a CI result and a review cannot drift apart on whose work it is.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.pull_request_stacks import PullRequestStackStore
from shannon.domain.models import CommitRef, RepositorySnapshot
from shannon.github.client import ReadsWhoWroteIt
from shannon.github.errors import GitHubAuthError, GitHubRefusedError

logger = logging.getLogger(__name__)

# How many merged pull requests' commits are kept. A list never changes once its pull request has
# merged, so nothing here expires, and the bound is only for a bot that runs for months. The oldest
# goes first.
HELD_LISTS = 512


class KnowsWhatLanded(Protocol):
    """The two halves of the question, apart because only the second may be cut off.

    A caller that gives GitHub a time limit asks the first before it: a cancel landing in a query
    is what every wait in the database is bounded there to avoid.
    """

    async def below(self, repository: RepositorySnapshot, number: int) -> Sequence[int]: ...

    async def commits_of(
        self, repository: RepositorySnapshot, numbers: Sequence[int]
    ) -> Mapping[str, int]: ...


def without(commits: Sequence[CommitRef], landed: Mapping[str, int]) -> list[CommitRef]:
    """A pull request's own commits: those that did not land with a layer below it."""
    return [commit for commit in commits if commit.sha not in landed]


class LandedBelow:
    """Reads which layers below a pull request have merged, and what each was made of."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], github: ReadsWhoWroteIt
    ) -> None:
        self._sessionmaker = sessionmaker
        self._github = github
        # Only what GitHub listed: a refusal is asked again, so access granted later counts at once.
        self._held: dict[tuple[int, int], tuple[str, ...]] = {}

    async def below(self, repository: RepositorySnapshot, number: int) -> Sequence[int]:
        """The merged pull requests below this one in its chain or stack, the bottom one first."""
        async with self._sessionmaker() as session:
            return await PullRequestStackStore(session).merged_below(
                github_repo_id=repository.github_repo_id, number=number
            )

    async def commits_of(
        self, repository: RepositorySnapshot, numbers: Sequence[int]
    ) -> Mapping[str, int]:
        """The SHA of every commit these were made of, with the pull request it came with.

        `numbers` as `below` gives them. A commit on two of the lists came with the lower one: the
        upper has it only for the reason this module is about.

        Raises while GitHub is down or asks for a wait, as every read beside this one does. One it
        refuses or no longer has leaves its commits counted, which is what they were before.
        """
        found: dict[str, int] = {}
        for number in numbers:
            for sha in await self._commits(repository, number):
                found.setdefault(sha, number)
        return found

    async def _commits(self, repository: RepositorySnapshot, number: int) -> Sequence[str]:
        key = (repository.github_repo_id, number)
        held = self._held.get(key)
        if held is not None:
            return held
        try:
            commits = await self._github.list_pull_request_commits(
                repository.owner, repository.name, number
            )
        except (GitHubAuthError, GitHubRefusedError):
            logger.warning(
                "GitHub refused to list the commits on %s#%s, which has merged, so they still "
                "count as work on the pull requests above it",
                repository.full_name,
                number,
                exc_info=True,
            )
            return ()
        if commits is None:
            return ()
        listed = tuple(commit.sha for commit in commits)
        if len(self._held) >= HELD_LISTS:
            self._held.pop(next(iter(self._held)))
        self._held[key] = listed
        return listed
