from __future__ import annotations

import asyncio
import zlib
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace
from typing import TypeVar

from shannon.domain.json import JsonObject
from shannon.domain.models import (
    CheckRun,
    CommitRange,
    CommitRef,
    CommitStats,
    Dismissal,
    IssueSnapshot,
    Label,
    PullRequestSnapshot,
    RepositorySnapshot,
    ReviewCommentSnapshot,
    ReviewSnapshot,
)
from shannon.domain.stacks import StackSnapshot
from shannon.github.errors import GitHubNotFoundError, GitHubRefusedError
from shannon.github.paging import PagedRead
from shannon.github.people import NO_ACCESS, Standing
from shannon.metrics import Operation

# The same shape the real client uses, so one helper answers for both stores.
_Item = TypeVar("_Item", PullRequestSnapshot, IssueSnapshot)


class FakeGitHubClient:
    """GitHubClient backed by dictionaries, for tests that must not touch the network.

    Every method of the Protocol, including `get_issue`, which was missing for long enough that
    nothing could drive `/issue` through this at all and so nothing ever did. A Protocol is
    structural and unchecked at runtime, so the gap was silent.

    The label writes are held rather than counted, because the workflow reads an item back and
    a fake that forgot what it was told would let a test pass on a change that never landed.
    """

    def __init__(
        self,
        *,
        repositories: dict[str, RepositorySnapshot] | None = None,
        pull_requests: dict[tuple[str, int], PullRequestSnapshot] | None = None,
        issues: dict[tuple[str, int], IssueSnapshot] | None = None,
        users: dict[str, int] | None = None,
        logins: dict[int, str] | None = None,
        compares: dict[tuple[str, str], CommitRange | None] | None = None,
        commits: dict[str, CommitStats | None] | None = None,
    ) -> None:
        # What a push did, keyed by the pair of SHAs asked about, and how much each commit
        # changed, keyed by its own. A key holding None is how a test says GitHub has collected
        # it: a missing key is a test that forgot to stock the fake, and the two want telling
        # apart. Stocked with nothing, both answer None, which is the quiet path.
        self.compares = compares or {}
        self.commits = commits or {}
        self.compare_calls: list[tuple[str, str, str]] = []
        # Which commits had their numbers read. The filter that drops merges and other people's
        # work runs before these calls, and counting the lines in a thread cannot show that: a
        # push that announces nothing looks identical whether it skipped the reads or made ten
        # of them and threw the answers away.
        self.stats_calls: list[tuple[str, str]] = []
        # Keyed the way the real path addresses one: a lowered full name and the number.
        self.pull_request_commits: dict[tuple[str, int], Sequence[CommitRef]] = {}
        self.commit_list_calls: list[tuple[str, int]] = []
        # Every login exists unless a test says otherwise, because almost no test is about a
        # login that does not. `{}` is how a test says the account is not there, and a mapping
        # rather than a set because what `/link` needs is the account's id, not a yes.
        self.users = users
        self.user_calls: list[str] = []
        # Which login each account id answers to now, for a caller following a rename. Derived
        # from `users` where a test stocked that, so the two directions cannot disagree about one
        # person. The default above cannot be inverted, because it makes an id out of a checksum
        # of the login and a checksum does not run backwards, so an id in neither map is an
        # account GitHub no longer has, which is the other thing this call can say.
        self.logins = logins or {found: name for name, found in (users or {}).items()}
        # With the owner each was asked as, because an empty one means an anonymous call.
        self.login_calls: list[tuple[int, str]] = []
        self.repositories = repositories or {}
        self.pull_requests = pull_requests or {}
        self.issues = issues or {}
        self.repository_calls: list[str] = []
        # Whose installation each of those was read with.
        self.repositories_read_as: list[str] = []
        # A pair of events for a test that needs to stop a caller here. The real client makes a
        # network round trip at this point, which is the window two overlapping commands
        # interleave in, and a test that waits out a guess at how long that takes is a test that
        # passes on a busy machine for the wrong reason.
        self.before_read: tuple[asyncio.Event, asyncio.Event] | None = None
        self.pull_request_calls: list[tuple[str, int]] = []
        self.issue_calls: list[tuple[str, int]] = []
        # Which lists were asked for, so a test can say a refresh narrowed to issues never went
        # near the pulls endpoint. Counting threads afterwards cannot show that: a repository
        # whose pull requests are all mirrored already looks the same either way.
        self.list_calls: list[tuple[str, str]] = []
        # Labels the fake has been told to write, keyed the same way the snapshots are, so a
        # read after a write sees what the write did.
        self.labels: dict[tuple[str, int], list[str]] = {
            key: [label.name for label in snapshot.labels]
            for store in (self.pull_requests, self.issues)
            for key, snapshot in store.items()
        }
        self.label_calls: list[tuple[str, tuple[str, int], str]] = []
        # What each login may do, read by `permission_for` (registration, `/unregister`, putting
        # people on items) and by assignability. Anything not named here is an admin.
        self.permissions: dict[str, str] = {}
        self.permission_calls: list[tuple[str, str]] = []
        # What each login may do and which account GitHub says it is, for a grant and for the
        # access gate. Kept apart from `permissions` on purpose, because the defaults point
        # opposite ways: anything not named here has no access and no account. Issue #94. A grant
        # must never be the default, and a test that forgot to stock this is then refused rather
        # than let in by accident.
        self.standings: dict[str, Standing] = {}
        self.standing_calls: list[tuple[str, str]] = []
        self.standing_error: Exception | None = None
        # Logins a test has declared to be people rather than organisations, and every
        # account this was asked about. Only `/link_team` asks.
        self.personal_accounts: set[str] = set()
        self.organisation_calls: list[str] = []
        self.error: Exception | None = None
        # Raised by the label writes alone, leaving the reads working. `error` fails every
        # call including the read that comes first, which is no use for showing what a
        # refused WRITE leaves behind: nothing has happened yet when the read fails.
        self.write_error: Exception | None = None
        # Raised by the two calls a refusal leans on, each alone. `error` fails everything
        # including the reads that come first, which is no use for showing what happens when the
        # ONE extra question cannot be put: the command is meant to carry on without its answer.
        self.login_error: Exception | None = None
        self.permission_error: Exception | None = None
        # Who has been put on which item, and every call that tried. The calls are recorded before
        # any staged failure is raised, so a test can assert what was asked for as well as what
        # landed.
        self.reviewers: dict[tuple[str, int], list[str]] = {}
        self.assignees: dict[tuple[str, int], list[str]] = {}
        self.people_calls: list[tuple[str, tuple[str, int], tuple[str, ...]]] = []
        # Who GitHub would refuse to assign. Anything not named here can be assigned, because that
        # is the ordinary case and a fake that refused by default would make every test say so.
        self.unassignable: set[str] = set()
        # What labels the repository itself has, by `owner/name`. Empty by default and not
        # stocked with anything plausible, so a test of the label command that forgot to say
        # which labels exist fails loudly rather than passing on a guess.
        self.repo_labels: dict[str, list[str]] = {}
        self.label_list_calls: list[str] = []
        # The repository's labels as objects with a colour, by `owner/name`, and every write to
        # them as (op, owner/name, label, new name, colour). Issue #246. Kept apart from
        # `label_calls`, which is what was done to ITEMS, so a test counting those is unmoved by
        # this bot making sure its own labels look right.
        self.label_colours_by_repo: dict[str, dict[str, str]] = {}
        self.label_colour_reads: list[str] = []
        self.definition_calls: list[tuple[str, str, str, str, str]] = []
        self.assignable_calls: list[tuple[str, str]] = []
        # Every comment written, as (owner/name, number, body). Issue #103.
        self.comments: list[tuple[str, int, str]] = []
        # Checks on a commit, keyed by sha. Issue #112. A key holding None means GitHub has
        # collected the commit, which is a different answer from a missing key: that one means
        # the test forgot to stock the fake, and it comes back empty so the test says so.
        self.check_runs: dict[str, Sequence[CheckRun] | None] = {}
        self.check_run_calls: list[tuple[str, str]] = []
        # Reviews on a pull request, keyed by (owner/name, number). Issue #155. A key holding
        # None is a pull request GitHub no longer has, which is a different answer from a missing
        # key: that one is a test that forgot to stock the fake, and it comes back empty.
        self.reviews: dict[tuple[str, int], Sequence[ReviewSnapshot] | None] = {}
        self.review_calls: list[tuple[str, int]] = []
        # Dismissed reviews on a pull request, keyed the same way and read the same way. Issue
        # #348. A missing key answers empty, which is GitHub not listing the dismissal yet.
        self.dismissals: dict[tuple[str, int], Sequence[Dismissal] | None] = {}
        self.dismissal_calls: list[tuple[str, int]] = []
        # Raised by this read alone, for the reason `review_comment_error` gives.
        self.dismissal_error: Exception | None = None
        # Inline comments on a pull request, keyed the same way and read the same way. Issue
        # #231. A missing key answers empty rather than raising, because every reply delivered
        # through the default stack asks, and a fake that raised for a test that never meant to
        # stock it would park the delivery and fail the drain behind it.
        self.review_comments: dict[tuple[str, int], Sequence[ReviewCommentSnapshot] | None] = {}
        self.review_comment_calls: list[tuple[str, int]] = []
        # Raised by this read alone. `error` fails every call, including the rebuild a note can
        # ask for, which is no use for showing what a reply does when only this one question fails.
        self.review_comment_error: Exception | None = None
        # The commits that touched one file, keyed the way the real read is addressed: a lowered
        # full name, the commit the history is read from, and the file. Issue #263. A missing key
        # answers None, the real client's answer for a commit GitHub does not have, which is the
        # quiet path: the review falls back to naming everybody rather than naming nobody.
        self.file_history: dict[tuple[str, str, str], Sequence[CommitRef] | None] = {}
        self.file_history_calls: list[tuple[str, str, str]] = []
        # Raised by this read alone, for the reason `review_comment_error` gives: a refused file
        # read is the case worth showing, and `error` would refuse the reads before it as well.
        self.file_history_error: Exception | None = None
        # Merge stacks, keyed the way the real read is addressed: a lowered full name and the
        # stack's number. Issue #289. A missing key answers None, the real client's answer for a
        # 404, which reads as a stack that is gone.
        self.stacks: dict[tuple[str, int], StackSnapshot] = {}
        self.stack_calls: list[tuple[str, int]] = []
        # Raised by this read alone, for the reason `review_comment_error` gives.
        self.stack_error: Exception | None = None

    async def get_repository(
        self, owner: str, name: str, *, account: str = ""
    ) -> RepositorySnapshot:
        full_name = f"{owner}/{name}"
        self.repository_calls.append(full_name)
        self.repositories_read_as.append(account or owner)
        if self.error is not None:
            raise self.error
        try:
            return self.repositories[full_name.lower()]
        except KeyError:
            raise GitHubNotFoundError(f"GitHub has nothing at /repos/{full_name}") from None

    async def user_id(self, login: str) -> int | None:
        self.user_calls.append(login)
        if self.error is not None:
            raise self.error
        if self.users is None:
            # Anybody, and a stable id per login so two calls about one person agree. A checksum
            # rather than `hash`, which is salted per process: `resolve_many` drops a mention
            # when a stored id disagrees with the item's, so a colliding id here is a test that
            # flips between runs and cannot be reproduced, because the seed has moved on. Above
            # every id the fixtures hand out, so a login nobody thought about cannot land on one
            # somebody wrote down.
            return 1_000_000_000 + zlib.crc32(login.lower().encode())
        return {name.lower(): found for name, found in self.users.items()}.get(login.lower())

    async def user_login(self, account_id: int, owner: str = "") -> str | None:
        self.login_calls.append((account_id, owner))
        if self.error is not None:
            raise self.error
        if self.login_error is not None:
            raise self.login_error
        return self.logins.get(account_id)

    async def get_pull_request(self, owner: str, name: str, number: int) -> PullRequestSnapshot:
        key = (f"{owner}/{name}".lower(), number)
        self.pull_request_calls.append(key)
        await self._hold()
        if self.error is not None:
            raise self.error
        try:
            return self.pull_requests[key]
        except KeyError:
            raise GitHubNotFoundError(
                f"GitHub has nothing at /repos/{owner}/{name}/pulls/{number}"
            ) from None

    async def _hold(self) -> None:
        if self.before_read is None:
            return
        reached, release = self.before_read
        reached.set()
        await release.wait()

    async def get_issue(self, owner: str, name: str, number: int) -> IssueSnapshot:
        key = (f"{owner}/{name}".lower(), number)
        self.issue_calls.append(key)
        if self.error is not None:
            raise self.error
        try:
            return self.issues[key]
        except KeyError:
            raise GitHubNotFoundError(
                f"GitHub has nothing at /repos/{owner}/{name}/issues/{number}"
            ) from None

    async def compare_commits(
        self, owner: str, name: str, base: str, head: str
    ) -> CommitRange | None:
        self.compare_calls.append((f"{owner}/{name}".lower(), base, head))
        if self.error is not None:
            raise self.error
        return self.compares.get((base, head))

    async def commit_stats(self, owner: str, name: str, sha: str) -> CommitStats | None:
        self.stats_calls.append((f"{owner}/{name}".lower(), sha))
        if self.error is not None:
            raise self.error
        return self.commits.get(sha)

    async def list_pull_request_commits(
        self, owner: str, name: str, number: int
    ) -> Sequence[CommitRef] | None:
        """Who wrote the commits on one pull request.

        `None` for a key nobody stocked, which is the real client's answer for a pull request that
        is gone - NOT the empty list, which is a pull request whose commits link to nobody. A test
        about a contributor who could not be resolved has to be able to say the second without
        saying the first.
        """
        self.commit_list_calls.append((f"{owner}/{name}".lower(), number))
        if self.error is not None:
            raise self.error
        return self.pull_request_commits.get((f"{owner}/{name}".lower(), number))

    async def list_commits_on_path(
        self, owner: str, name: str, *, sha: str, file_path: str
    ) -> Sequence[CommitRef] | None:
        key = (f"{owner}/{name}".lower(), sha, file_path)
        self.file_history_calls.append(key)
        if self.file_history_error is not None:
            raise self.file_history_error
        if self.error is not None:
            raise self.error
        return self.file_history.get(key)

    async def get_stack(self, owner: str, name: str, number: int) -> StackSnapshot | None:
        key = (f"{owner}/{name}".lower(), number)
        self.stack_calls.append(key)
        if self.stack_error is not None:
            raise self.stack_error
        if self.error is not None:
            raise self.error
        return self.stacks.get(key)

    async def list_open_pull_requests(
        self, repository: RepositorySnapshot
    ) -> Sequence[PullRequestSnapshot]:
        return self._open("pulls", self.pull_requests, repository)

    async def list_open_issues(self, repository: RepositorySnapshot) -> Sequence[IssueSnapshot]:
        return self._open("issues", self.issues, repository)

    def _open(
        self, kind: str, store: Mapping[tuple[str, int], _Item], repository: RepositorySnapshot
    ) -> list[_Item]:
        """The open half of whatever this fake was stocked with, for the named repository.

        Filtered on `closed` rather than returning everything, so a test can put a closed item in
        the store and say out loud that a refresh does not reach for it. Sorted by number, because
        the real client sorts by what moved last and a test asserting on the order of what was
        mirrored needs an order it can predict.
        """
        self.list_calls.append((kind, repository.full_name))
        if self.error is not None:
            raise self.error
        wanted = repository.full_name.lower()
        return [
            snapshot
            for (full_name, _), snapshot in sorted(store.items())
            if full_name == wanted and not snapshot.closed
        ]

    async def list_labels(self, owner: str, name: str) -> Sequence[str]:
        key = f"{owner}/{name}".lower()
        self.label_list_calls.append(key)
        if self.error is not None:
            raise self.error
        return list(self.repo_labels.get(key, []))

    async def label_colours(self, owner: str, name: str) -> dict[str, str]:
        key = f"{owner}/{name}".lower()
        self.label_colour_reads.append(key)
        if self.error is not None:
            raise self.error
        return dict(self.label_colours_by_repo.get(key, {}))

    async def create_label(self, owner: str, name: str, label: str, colour: str) -> None:
        key = f"{owner}/{name}".lower()
        self.definition_calls.append(("create", key, label, "", colour))
        if self.write_error is not None:
            raise self.write_error
        held = self.label_colours_by_repo.setdefault(key, {})
        if any(existing.casefold() == label.casefold() for existing in held):
            # GitHub's answer to a name the repository already has.
            raise GitHubRefusedError(f"GitHub refused to create {label!r}: already_exists")
        held[label] = colour

    async def update_label(
        self, owner: str, name: str, label: str, *, new_name: str, colour: str
    ) -> None:
        key = f"{owner}/{name}".lower()
        self.definition_calls.append(("update", key, label, new_name, colour))
        if self.write_error is not None:
            raise self.write_error
        held = self.label_colours_by_repo.setdefault(key, {})
        found = next((existing for existing in held if existing.casefold() == label.casefold()), "")
        if not found:
            raise GitHubNotFoundError(f"GitHub has no label {label!r}")
        del held[found]
        held[new_name] = colour
        # A rename moves the label on every item carrying it, which is the point of making one.
        for item in [item for item in self.labels if item[0] == key]:
            self.labels[item] = [
                new_name if on.casefold() == found.casefold() else on for on in self.labels[item]
            ]
            self._restate(item)

    async def list_check_runs(self, owner: str, name: str, sha: str) -> Sequence[CheckRun] | None:
        self.check_run_calls.append((f"{owner}/{name}".lower(), sha))
        if self.error is not None:
            raise self.error
        return self.check_runs.get(sha, [])

    async def list_reviews(
        self, repository: RepositorySnapshot, number: int
    ) -> Sequence[ReviewSnapshot] | None:
        key = (repository.full_name.lower(), number)
        self.review_calls.append(key)
        if self.error is not None:
            raise self.error
        return self.reviews.get(key, [])

    async def list_dismissals(
        self, repository: RepositorySnapshot, number: int
    ) -> Sequence[Dismissal] | None:
        key = (repository.full_name.lower(), number)
        self.dismissal_calls.append(key)
        if self.dismissal_error is not None:
            raise self.dismissal_error
        if self.error is not None:
            raise self.error
        return self.dismissals.get(key, [])

    async def list_review_comments(
        self, repository: RepositorySnapshot, number: int
    ) -> Sequence[ReviewCommentSnapshot] | None:
        key = (repository.full_name.lower(), number)
        self.review_comment_calls.append(key)
        if self.review_comment_error is not None:
            raise self.review_comment_error
        if self.error is not None:
            raise self.error
        return self.review_comments.get(key, [])

    async def add_comment(self, owner: str, name: str, number: int, body: str) -> None:
        # Refused before it is recorded, unlike the label writes below. `comments` is read as
        # what GitHub HOLDS rather than what it was asked for, and a test about an outage means
        # to say nothing was published.
        if self.write_error is not None:
            raise self.write_error
        if self.error is not None:
            raise self.error
        self.comments.append((f"{owner}/{name}".lower(), number, body))

    async def add_label(self, owner: str, name: str, number: int, label: str) -> None:
        key = (f"{owner}/{name}".lower(), number)
        self.label_calls.append(("add", key, label))
        if self.write_error is not None:
            raise self.write_error
        if self.error is not None:
            raise self.error
        # GitHub matches a label name without regard to case. A label the item has already is not
        # added twice, and one the repository has goes on in the repository's spelling.
        held = self.label_colours_by_repo.get(key[0])
        known = [*(held or ()), *self.repo_labels.get(key[0], ())]
        spelled = next((on for on in known if on.casefold() == label.casefold()), label)
        on_item = self.labels.setdefault(key, [])
        if not any(on.casefold() == label.casefold() for on in on_item):
            on_item.append(spelled)
        # GitHub makes a label nobody defined, in its own grey, which is how the old ones got
        # their look. Only where the repository's labels are being kept at all.
        if held is not None and not any(on.casefold() == label.casefold() for on in held):
            held[label] = "ededed"
        self._restate(key)

    async def remove_label(self, owner: str, name: str, number: int, label: str) -> None:
        key = (f"{owner}/{name}".lower(), number)
        self.label_calls.append(("remove", key, label))
        if self.write_error is not None:
            raise self.write_error
        if self.error is not None:
            raise self.error
        self.labels[key] = [
            held for held in self.labels.get(key, []) if held.casefold() != label.casefold()
        ]
        self._restate(key)

    async def request_reviewers(
        self, owner: str, name: str, number: int, logins: Sequence[str]
    ) -> None:
        key = (f"{owner}/{name}".lower(), number)
        self.people_calls.append(("request_reviewers", key, tuple(logins)))
        self._refuse_if_staged()
        self.reviewers.setdefault(key, []).extend(logins)

    async def remove_reviewers(
        self, owner: str, name: str, number: int, logins: Sequence[str]
    ) -> None:
        key = (f"{owner}/{name}".lower(), number)
        self.people_calls.append(("remove_reviewers", key, tuple(logins)))
        self._refuse_if_staged()
        wanted = {login.casefold() for login in logins}
        self.reviewers[key] = [
            held for held in self.reviewers.get(key, []) if held.casefold() not in wanted
        ]

    async def add_assignees(
        self, owner: str, name: str, number: int, logins: Sequence[str]
    ) -> None:
        key = (f"{owner}/{name}".lower(), number)
        self.people_calls.append(("add_assignees", key, tuple(logins)))
        self._refuse_if_staged()
        # Silently dropped, exactly as GitHub does it. A test that forgets the assignability
        # check should see the same nothing-happened a user would.
        self.assignees.setdefault(key, []).extend(
            login for login in logins if self._would_assign(login)
        )

    async def remove_assignees(
        self, owner: str, name: str, number: int, logins: Sequence[str]
    ) -> None:
        key = (f"{owner}/{name}".lower(), number)
        self.people_calls.append(("remove_assignees", key, tuple(logins)))
        self._refuse_if_staged()
        wanted = {login.casefold() for login in logins}
        self.assignees[key] = [
            held for held in self.assignees.get(key, []) if held.casefold() not in wanted
        ]

    async def can_be_assigned(self, owner: str, name: str, login: str) -> bool:
        self.assignable_calls.append((f"{owner}/{name}".lower(), login))
        self._refuse_if_staged()
        return self._would_assign(login)

    def _would_assign(self, login: str) -> bool:
        """Whether this fake's GitHub would take them, decided the way GitHub decides it.

        Off the permission, because an assignee needs write access or better. These two used to
        be unrelated pieces of state with opposite defaults, so no test could tell a refusal for
        no access apart from a refusal for any other reason, which is the confusion issue #133
        was reported as.

        `unassignable` stays as the override, because "has write access and GitHub refuses
        anyway" is a real answer the permission alone cannot express, and it is the one case a
        refusal has no good explanation for.
        """
        if login.casefold() in self.unassignable:
            return False
        return self.permissions.get(login.lower(), "admin") not in {"none", "read"}

    def _refuse_if_staged(self) -> None:
        if self.write_error is not None:
            raise self.write_error
        if self.error is not None:
            raise self.error

    def set_labels(self, key: tuple[str, int], names: list[str]) -> None:
        """Arrange the labels an item is already carrying, the way a repository would have them.

        Through this rather than by assigning to `labels` directly, or the snapshot handed back
        by the next read still carries whatever the fake was built with and the arrangement
        never reaches the code under test.
        """
        self.labels[key] = list(names)
        self._restate(key)

    async def is_organisation(self, owner: str) -> bool:
        """Whether an account is an organisation, out of a set.

        Answers True unless a test says otherwise. Teams are the only thing that asks, and a
        team mapping made against a personal account is refused - so a default of False
        would refuse every team test in the suite for a reason none of them is about.
        """
        self.organisation_calls.append(owner.lower())
        if self.error is not None:
            raise self.error
        return owner.lower() not in self.personal_accounts

    async def permission_for(self, owner: str, name: str, login: str) -> str:
        """What one account may do to one repository, out of a dictionary.

        Answers `admin` unless a test says otherwise, because almost no test here is about
        somebody who is not one, and `none` is what GitHub answers for an account with no
        relationship to the repository.
        """
        self.permission_calls.append((f"{owner}/{name}".lower(), login))
        if self.permission_error is not None:
            raise self.permission_error
        if self.error is not None:
            raise self.error
        return self.permissions.get(login.lower(), "admin")

    async def collaborator_standing(self, owner: str, name: str, login: str) -> Standing:
        """What one account may do to one repository and whose it is, out of a dictionary.

        Answers no access and no account unless a test says otherwise, unlike `permission_for`
        beside it. That one only ever restricts, so admin is the default that lets a test get on
        with what it is about; this one grants, and a default that let people in would pass a
        test that never meant to grant anything. Issue #94.
        """
        self.standing_calls.append((f"{owner}/{name}".lower(), login))
        if self.standing_error is not None:
            raise self.standing_error
        if self.error is not None:
            raise self.error
        return self.standings.get(login.lower(), Standing(NO_ACCESS, None))

    def _restate(self, key: tuple[str, int]) -> None:
        """Put the labels back on the stored snapshot, so a later fetch agrees with the writes.

        Without this the fake would answer every read with the labels it was built with, and a
        test could set a status twice and see the second call believe the first never happened.
        """
        held = tuple(Label(name=name) for name in self.labels.get(key, []))
        if key in self.pull_requests:
            self.pull_requests[key] = replace(self.pull_requests[key], labels=held)
        if key in self.issues:
            self.issues[key] = replace(self.issues[key], labels=held)


class FakeGitHubTransport:
    """The board reader's transport backed by a dictionary of bodies, for a container under test.

    Issue #271. The board reader used to be built over `github`, so `FakeGitHubClient` answered
    these three reads for it; it is built over the transport now, and this is what stands in for
    that. `TestTheWireFromTheContainer` stocks it with the account and the board's fields. Every
    other container under test reads no board, and an unstocked path answers an empty list.
    """

    def __init__(self, bodies: Mapping[str, object] | None = None) -> None:
        # Bodies keyed by path, and what was asked of them: the path, the query and whose
        # authorisation it carried, which since issue #170 is a person's rather than the App's.
        self.bodies: dict[str, object] = dict(bodies or {})
        self.reads: list[tuple[str, dict[str, str | int], str]] = []
        self.patches: list[tuple[str, str, JsonObject]] = []

    async def get_json(
        self,
        path: str,
        *,
        operation: Operation,
        owner: str = "",
        token: str = "",
        **params: str | int,
    ) -> object:
        self.reads.append((path, params, token))
        return self.bodies.get(path, [])

    async def get_pages(
        self,
        path: str,
        *,
        operation: Operation,
        owner: str = "",
        token: str = "",
        **params: str | int,
    ) -> AsyncIterator[object]:
        self.reads.append((path, params, token))
        yield self.bodies.get(path, [])

    async def get_pages_since(
        self,
        path: str,
        *,
        operation: Operation,
        etag: str | None = None,
        owner: str = "",
        token: str = "",
        **params: str | int,
    ) -> PagedRead:
        """One page, and never a 304.

        Answering `pages=None` would need this fake to model what it last handed out, and nothing
        asking it for a container wants that: the board reader's conditional path has its own
        stand-in beside its own tests. No validator either, which keeps the reader from caching
        against a fake that cannot validate.
        """
        self.reads.append((path, params, token))
        return PagedRead(etag=None, pages=(self.bodies.get(path, []),))

    async def patch_json(
        self, path: str, *, operation: Operation, owner: str, token: str = "", json: JsonObject
    ) -> None:
        self.patches.append((path, token, json))


class ClosingGitHub(FakeGitHubClient):
    """Records that Container.aclose reached it, which is how closing is observed.

    `raises` stages the case where the HTTP client throws on the way out and the database pool
    must still be released.
    """

    def __init__(self, *, raises: bool = False) -> None:
        super().__init__()
        self.raises = raises
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True
        if self.raises:
            raise RuntimeError("the HTTP pool had already gone")
