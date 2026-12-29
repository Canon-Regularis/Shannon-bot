"""Who a message is for, turned into what Discord needs to reach them.

Three things ask this and get the same answer: a CI result, which tells whoever a build concerns;
every requested review coming back approving, which tells the author and assignees; and a pull
request switching into or out of draft, which tells its reviewers, assignees and author, bar
whoever pressed the button, that the ask is made or withdrawn. All three need the same three
reads, and each of those reads is done the way it is for a reason worth writing down once rather
than three times.

A review asking for changes asks only the first half, who made the code (issue #263). Its names
reach Discord through the note mirror, which already names the reviewer without ringing them, but
which commits count as somebody's work is decided here, by the same rule as a CI result, so the
two cannot drift apart on it. Both leave out first what landed with a merged layer below, through
`landed.without` (issue #349).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from shannon.db.stores.muted_members import MutedMemberStore
from shannon.db.stores.team_links import TeamLinkStore
from shannon.db.stores.user_links import UserLinkStore
from shannon.discord_bot.threads import Notify
from shannon.domain.models import Actor, CommitRef, PullRequestSnapshot


@dataclass(frozen=True, slots=True)
class Audience:
    """The people a message may name, and which of them it may ring.

    Named fields rather than the three-tuple this replaces, because the third is not a third
    mapping of the same kind: `notify` is the allow-list handed to Discord, and a caller that
    passed it where `mentions` belongs would build a message naming nobody and ringing nobody
    without failing anywhere a test would see.
    """

    mentions: dict[str, int]
    roles: dict[str, int]
    notify: Notify


def author_and_assignees(item: PullRequestSnapshot) -> tuple[Actor, ...]:
    """Who a pull request waits on once the reviewing is done.

    The approval round-up asks this directly: every review asked for has come back approving,
    which is the moment a pull request stops being the reviewers' problem and becomes its
    author's. `everyone_who_worked_on_it` builds on it for every CI result, pass or fail, and adds
    whoever wrote the commits.

    Deduped by lowered login, because GitHub keeps the author and the assignee lists apart and
    somebody on both would otherwise be named twice in one sentence and rung twice for one event.

    The author goes FIRST, which is deliberately the opposite of the draft switch's order. There
    the author is added last so an author who is also assigned keeps the place the assignee list
    gave them; here they are the person who has to act on the news, so they lead.
    """
    author = (item.author,) if item.author else ()
    people = {person.login.lower(): person for person in (*author, *item.assignees)}
    return tuple(people.values())


# What one message may ring. `MutedMemberStore.may_be_pinged` takes no cap of its own, and says
# why: every caller before this one was bounded by GitHub, which allows ten assignees and fifteen
# requested reviewers. Commit authors are bounded by nothing a server controls - a long-lived
# branch can carry contributions from dozens of accounts - and Discord refuses a message naming
# more than a hundred, which costs the whole announcement rather than the extra names.
PEOPLE_RUNG = 50


def everyone_who_worked_on_it(
    item: PullRequestSnapshot, commits: Sequence[CommitRef]
) -> tuple[Actor, ...]:
    """Everybody a CI result is news to: the author, the assignees, and whoever wrote the code.

    `author_and_assignees` generalised. A pull request's commits are read for their accounts, so
    somebody who pushed to a branch they neither opened nor were assigned is told their jobs went
    green - which is the whole of issue #164, and the thing a snapshot alone cannot answer.

    **Whoever caused the run is deliberately kept, not dropped.** That is the opposite of
    `draft_lines._who_to_tell`, which removes whoever pressed the button, author or not, because
    "they know: they pressed it" (issue #230). The two sit one directory apart and the difference
    is the point: pressing a button is an act somebody already knows the outcome of, while a
    suite finishing is NEWS, and the person it is most news to is the one who pushed.
    `format_everyone_approved` argues the same way about the last approver. Somebody who would
    rather not hear it has `/mentions off`, which is the one place this is anybody's choice.

    Merges are dropped. A merge commit's account is whoever pressed "Update branch", which is
    frequently a reviewer tidying somebody else's pull request - and because the commit never
    leaves the branch, keeping it would ring that reviewer on every suite for the rest of the pull
    request's life. That is the bug this function exists to fix, arriving through a side door.

    A commit GitHub could not link to an account adds nobody, which is the honest answer rather
    than a gap: the address it was written under holds no account, so there is no one to ring.

    Capped at `PEOPLE_RUNG`, with the author and assignees first so the names that fall off are
    contributors to a branch long enough for the count to matter.
    """
    people = {
        person.login.lower(): person
        for person in (*author_and_assignees(item), *_committers(commits))
    }
    return tuple(people.values())[:PEOPLE_RUNG]


def author_and_committers(author: Actor | None, commits: Sequence[CommitRef]) -> tuple[Actor, ...]:
    """Who a review asking for changes is for when it cannot say which files: the pull request's
    author, then whoever wrote its commits. Issue #263.

    Not `everyone_who_worked_on_it`, because assignees are left out: a request for changes is
    work for whoever made the code, and an assignee who wrote none of it has nothing to change.
    Taking the author on its own rather than a pull request is also why this is a function of its
    own - a review's webhook carries who opened the pull request, and nothing else a
    `PullRequestSnapshot` would need, so asking GitHub for one would be a read spent on a name the
    payload already gave.

    The same merge rule as a CI result, through `_committers`, and for the same reason: whoever
    pressed "Update branch" made none of the code a review is asking to change.

    The author first, then the committers in the order GitHub listed them, once each by lowered
    login, and capped at `PEOPLE_RUNG` so the names that fall off are contributors to a branch
    long enough for the count to matter. A deleted author adds nobody, and the committers are
    still somebody.
    """
    first = (author,) if author else ()
    people = {person.login.lower(): person for person in (*first, *_committers(commits))}
    return tuple(people.values())[:PEOPLE_RUNG]


def _committers(commits: Sequence[CommitRef]) -> Iterator[Actor]:
    """The accounts behind a pull request's commits, merges and accountless commits left out.

    One rule for every caller, so the CI result and the review asking for changes cannot drift
    apart on who counts as having written the code. Why merges and accountless commits add nobody
    is set out on `everyone_who_worked_on_it`.
    """
    return (commit.author for commit in commits if commit.author is not None and not commit.merge)


async def reachable(
    session: AsyncSession,
    *,
    guild_id: int,
    people: Sequence[Actor],
    teams: Sequence[Actor],
) -> Audience:
    """Names into mentions, and the allow-list that decides which of them ring.

    The ids travel with the logins because GitHub frees a login when an account is renamed or
    deleted, and without the id a mention meant for one person reaches whoever took the name.
    Roles are absent from the allow-list on purpose: Discord rings everybody holding a role and a
    member cannot opt out of one, so putting a role id there would claim a control that does not
    exist.

    Takes a session rather than a sessionmaker, so a caller already inside one is not made to open
    a second. Everything here is a read.
    """
    mentions = await UserLinkStore(session).resolve_many(
        guild_id=guild_id, people={person.login: person.github_user_id for person in people}
    )
    # No empty-mapping guard on either: both stores answer one without asking the database.
    roles = await TeamLinkStore(session).resolve_many(
        guild_id=guild_id, people=dict.fromkeys((team.login for team in teams), None)
    )
    notify = await MutedMemberStore(session).may_be_pinged(guild_id=guild_id, ids=mentions.values())
    return Audience(mentions=dict(mentions), roles=dict(roles), notify=notify)
