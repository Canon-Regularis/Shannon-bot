from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Protocol, Self

from shannon.domain.enums import ObjectType, Priority
from shannon.domain.priority import parse_priority
from shannon.domain.stacks import StackRef


@dataclass(frozen=True, slots=True)
class RepositoryRef:
    """Owner and name pulled out of a GitHub link, plus the object number if the link had one."""

    owner: str
    name: str
    number: int | None = None

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True, slots=True)
class Actor:
    login: str
    github_user_id: int | None = None
    # Accepted only as an `https://` URL. Discord fetches the thumbnail itself and answers the
    # whole message with a 400 if it cannot, so a malformed one costs the panel the block that
    # carried it rather than just its picture.
    avatar_url: str | None = None


@dataclass(frozen=True, slots=True)
class Label:
    name: str
    color: str | None = None


@dataclass(frozen=True, slots=True)
class LabelMove:
    """One label going on or coming off, which GitHub reports one at a time.

    Four labels applied at once arrive as four deliveries. A label cannot be both a priority and a
    status, which `test_the_two_groups_cannot_both_claim_a_label` pins.
    """

    name: str
    added: bool
    # Read off the name whichever way the label is moving: `urgent` is a priority label coming
    # off as much as going on. UNSET where the name says nothing about priority.
    priority: Priority = Priority.UNSET
    # Whether the name is a status label, in today's `status: <column>` spelling or the one before
    # issue #246. A flag rather than the status it reads as, because a column this bot has no
    # status for - `status: Ready To Merge` - is still a status label moving, and is said as one.
    is_status: bool = False


@dataclass(frozen=True, slots=True)
class RepositorySnapshot:
    github_repo_id: int
    owner: str
    name: str
    html_url: str
    # None means GitHub did not say. A webhook payload always carries the flag, but a trimmed or
    # cached body may not, and reading a missing field as public would state something unchecked.
    private: bool | None = None
    # The GitHub account id of whoever owns the repository, or None where GitHub did not say. A
    # login changes when an account is renamed and moves when a repository is transferred, and
    # only the id tells those two apart. Found reviewing #201.
    owner_id: int | None = None
    # The branch pull requests land on unless they say otherwise, or None where GitHub did not
    # say. Never stored: read from each delivery, so a renamed default branch is current at once.
    # Tells a merge that reached it from one into another branch, and is nobody's branch when the
    # chains made by hand are worked out. Where it is None, neither is done. Issue #289.
    default_branch: str | None = None

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True, slots=True, kw_only=True)
class ItemSnapshot:
    """What every GitHub object the bot mirrors has in common.

    Keyword-only so a subclass can add fields without minding where they land in the ordering.
    """

    repository: RepositorySnapshot
    github_object_id: int
    number: int
    title: str
    html_url: str
    state: str
    author: Actor | None = None
    assignees: tuple[Actor, ...] = ()
    labels: tuple[Label, ...] = ()
    updated_at: datetime | None = None
    action: str | None = None
    # Empty where they wrote nothing, which GitHub sends as a null rather than an empty string,
    # and which the block reads as a section to leave out rather than one to render blank.
    body: str = ""
    # When the item was opened, or None where GitHub did not say. A draft card carried it alone
    # until issue #259, which reads it on an issue and a pull request too: the names a description
    # writes ring only while the item is new, and a year-old issue first seen today is not.
    created_at: datetime | None = None

    @property
    def label_names(self) -> tuple[str, ...]:
        return tuple(label.name for label in self.labels)

    @property
    def display_state(self) -> str:
        return (self.state or "open").lower()

    @property
    def closed(self) -> bool:
        """Anything that is not open. A merged pull request counts, because it is closed too."""
        return self.display_state != "open"

    @property
    def priority(self) -> Priority:
        return parse_priority(self.label_names)

    def corrected(self, *, title: str, state: str, html_url: str) -> Self:
        """This snapshot with the three fields a stored row is allowed to overrule.

        Offered here rather than reached for by the caller: `dataclasses.replace` wants a
        dataclass and the sync path holds its snapshots as `TrackedSnapshot`, which is a
        protocol. Asking the snapshot to do it keeps that path from having to know it is one.
        """
        return replace(self, title=title, state=state, html_url=html_url)

    def relabelled(self, labels: tuple[Label, ...]) -> Self:
        """This snapshot carrying a different set of labels, for the same reason as above."""
        return replace(self, labels=labels)


@dataclass(frozen=True, slots=True, kw_only=True)
class PullRequestSnapshot(ItemSnapshot):
    reviewers: tuple[Actor, ...] = ()
    # Kept apart from the people asked. Discord writes a role mention differently from a person's;
    # `/link` binds a login without GitHub being asked, so a slug looked up among logins is how
    # somebody becomes the `security` team; a team's request closes when GitHub drops the slug.
    reviewer_teams: tuple[Actor, ...] = ()

    # Who this event asked, as opposed to who is on the pull request. GitHub names them at the top
    # level of a `review_requested` payload and only for a party not already requested, which is
    # the only thing separating "asked again" from "still asked" when the lists either side match.
    person_asked_now: Actor | None = None
    team_asked_now: Actor | None = None

    merged: bool = False

    # Issue #112 needs it to tell a CI result about this pull request from one about a commit it
    # has moved off: a new push cancels the run before it, which completes as `cancelled` and
    # looks like a failure. Empty on snapshots built from the ISSUES shape, which carries no head.
    head_sha: str = ""
    # GitHub runs CI on a draft like any other pull request, so the checks path has to know.
    draft: bool = False

    # The branch this pull request merges into, and the branch it merges from. Empty on the
    # ISSUES shape, which carries neither. The head is kept only for a branch in this same
    # repository: a fork's branch is often called `main`, and every pull request targeting `main`
    # would otherwise read as stacked on it. Issue #289.
    base_ref: str = ""
    head_ref: str = ""
    # The GitHub stack this pull request is in, as its own payload says, or None where it says
    # nothing. A REST read may leave it off even for a stacked pull request, so nothing decides a
    # pull request has left a stack from a snapshot that did not come from a webhook.
    stack: StackRef | None = None

    object_type: ObjectType = field(default=ObjectType.PR, init=False)

    @property
    def display_state(self) -> str:
        """Open, closed, or merged; GitHub carries merging as a flag beside the state.

        Do not shorten to a bare `super()`: `slots=True` rebuilds the class and the bare form's
        closure cell still points at the one it replaced, which raises before Python 3.14.
        """
        if self.merged:
            return "merged"
        return super(PullRequestSnapshot, self).display_state


@dataclass(frozen=True, slots=True, kw_only=True)
class IssueSnapshot(ItemSnapshot):
    closed_at: datetime | None = None

    object_type: ObjectType = field(default=ObjectType.ISSUE, init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class TicketSnapshot(ItemSnapshot):
    """A draft item on a GitHub project board, belonging to no repository of its own.

    `repository` is the one the guild registered, because resolving a Discord guild goes through a
    repository row.

    The inherited author, assignee and label fields were empty until issue #182: the board read
    asked GitHub for Title and Status alone, so a card could carry nothing else. They are filled
    now, from the project item and from the board's own fields.
    """

    # The board's own column name, not one of our statuses; the mapping lives with the policies.
    column: str | None = None
    project_number: int | None = None
    # Issue #182. The board's own fields, carried as the TEXT the board holds rather than as one of
    # this project's enums - the same bargain `column` above already makes, and for the same reason:
    # turning a board's option into a status is a domain decision that lives with the policies.
    #
    # `priority_name` rather than reusing the inherited `priority`, which is derived from labels and
    # is `UNSET` for a card whatever the board says. A draft has no labels to derive one from.
    priority_name: str | None = None
    story_point: str | None = None
    iteration: str | None = None
    area: str | None = None

    object_type: ObjectType = field(default=ObjectType.TICKET, init=False)


@dataclass(frozen=True, slots=True)
class CommentSnapshot:
    """A GitHub comment, and the number of the item it was left on.

    By number rather than id: GitHub reports a pull request's issue id in comment payloads,
    which never matches the pull request id stored against the tracked item."""

    repository: RepositorySnapshot
    item_number: int
    comment_id: int
    html_url: str
    body: str
    # Required, and above the fields with defaults so that it has to be: the read that finds a
    # note's item does not fail on a missing kind, it matches nothing, which reads as an item
    # nobody tracks and drops the comment for good. GitHub marks a pull request in the payload.
    object_type: ObjectType
    author: Actor | None = None
    created_at: datetime | None = None

    @property
    def note_key(self) -> str:
        return f"comment:{self.comment_id}"

    @property
    def replying_to(self) -> tuple[Actor, ...]:
        """Nobody: GitHub threads nothing on the conversation tab, so a comment there answers
        no comment in particular."""
        return ()


@dataclass(frozen=True, slots=True)
class FileAuthors:
    """One file a review asking for changes commented on, and who made it. Issue #263.

    `authors` is who the line names, and so who it rings: a person is only ever rung beside a
    `<@id>` the message shows. `more` counts the rest, so a file with more authors than the line
    has room for says how many it left out rather than leaving them out without a word.
    """

    path: str
    # Empty when every commit that touched the file is a merge or has no GitHub account behind
    # it, which the line says as an unknown author rather than as nobody.
    authors: tuple[Actor, ...] = ()
    more: int = 0
    # The merged pull request below this one whose commits alone touched the file (#349). They are
    # still on this one's list, and `authors` is then whoever opened this one, whose it is now.
    came_with: int | None = None


@dataclass(frozen=True, slots=True)
class ChangesAsked:
    """Whom a review asking for changes asks, in one of two shapes. Issue #263.

    `files` when the review's inline comments say which files it is about and GitHub said who made
    each of them. `everyone` otherwise - no inline comments, too many files, a commit the pull
    request has moved off, or a read GitHub refused - which is the pull request's author and every
    commit author. Never both: the message is written from whichever one is set, and so is the list
    of people it rings, which is what keeps the two from disagreeing.
    """

    files: tuple[FileAuthors, ...] = ()
    everyone: tuple[Actor, ...] = ()
    # The files the message had no room left to name, counted on a line of their own so the list
    # never reads as the whole of what the review commented on. Nobody on them is rung, for the
    # reason `FileAuthors.more` gives: nobody is rung who is not shown.
    more_files: int = 0

    @property
    def rung(self) -> tuple[Actor, ...]:
        """Everybody the message names, once each.

        Deduped by lowered login, because somebody who made four of the files is named on four
        lines and is still one person to ring once.
        """
        # On `files` itself rather than on whether anybody is in them: a review on files nobody can
        # be named for rings nobody, never the `everyone` the message does not show.
        named = [person for file in self.files for person in file.authors]
        people: dict[str, Actor] = {}
        for person in named if self.files else self.everyone:
            people.setdefault(person.login.lower(), person)
        return tuple(people.values())


@dataclass(frozen=True, slots=True)
class ReviewSnapshot:
    """A submitted pull request review.

    `state` is GitHub's own spelling, which differs by route: webhooks send `approved`, the REST
    API `APPROVED`. Read it through `verdict`, which lowercases it. Issue #270.
    """

    repository: RepositorySnapshot
    item_number: int
    review_id: int
    html_url: str
    body: str
    state: str
    author: Actor | None = None
    created_at: datetime | None = None
    # The commit the review was made on. Issue #263 reads which commits touched a file from here
    # rather than from the branch's head, which may have moved since. Empty where GitHub did not
    # say, which reads downstream as a commit nobody can find the files' history at.
    commit_id: str = ""
    # Who opened the pull request, off the webhook's own `pull_request` block, so a review asking
    # for changes can name them without asking GitHub for the pull request. None for a deleted
    # account, and on a review read from the REST list, which carries no pull request at all.
    pull_request_author: Actor | None = None
    # Set only on a review asking for changes, by the mirror before it resolves anybody. Issue #263.
    changes_asked: ChangesAsked | None = None

    # Only pull requests have reviews.
    object_type: ObjectType = field(default=ObjectType.PR, init=False)

    @property
    def note_key(self) -> str:
        return f"review:{self.review_id}"

    @property
    def replying_to(self) -> tuple[Actor, ...]:
        """Whom a review asking for changes asks, and nobody for any other review. Issue #263.

        A review answers the pull request rather than a comment on it, so until #263 this was
        always empty. A request for changes is addressed to whoever has to make them, which is
        the people who made the code it is about, and they reach the ring through here exactly
        as the people a reply answers do: linked, muted and named-but-not-rung by the same rules.
        """
        return self.changes_asked.rung if self.changes_asked is not None else ()

    @property
    def verdict(self) -> str:
        return (self.state or "").lower()


@dataclass(frozen=True, slots=True)
class DismissedReview:
    """A review somebody dismissed, as the delivery about it says it. Issue #348.

    Not a `ReviewSnapshot`: that one is a note to mirror, and this is something done to a note
    already in its thread. What the review was before is not here, because GitHub rewrites a
    review before it sends the delivery, so its state only says `dismissed`. `Dismissal` has it.
    """

    repository: RepositorySnapshot
    item_number: int
    review_id: int
    html_url: str
    # Whose review it was, and None for an account GitHub no longer has.
    author: Actor | None = None
    # Whoever pressed the button, or whoever pushed where a new commit dismissed it.
    dismissed_by: Actor | None = None
    # When the pull request last changed, which is the nearest thing the delivery has to when
    # this happened: it carries no time for the dismissal itself.
    dismissed_at: datetime | None = None

    @property
    def note_key(self) -> str:
        """One line per review. GitHub has no way to bring a dismissed review back."""
        return f"dismissed:{self.review_id}"


@dataclass(frozen=True, slots=True)
class Dismissal:
    """What GitHub's list of events says about one dismissed review. Issue #348."""

    review_id: int
    # What the review said before, lowercased the way `ReviewSnapshot.verdict` is.
    verdict: str
    # What whoever dismissed it wrote, and empty where GitHub holds nothing.
    reason: str = ""
    # Whether a push made the review stale, rather than somebody pressing the button.
    by_commit: bool = False


@dataclass(frozen=True, slots=True)
class ReviewCommentSnapshot:
    """One inline comment left on a pull request's diff, numbered separately from issue comments.

    The two can share an id and need separate key spaces. `line` is the end of the range as the
    branch stands now, `start_line` is set only on a multi-line comment, and `original_line` is
    where it was written, the only one left once the diff has moved under it."""

    repository: RepositorySnapshot
    item_number: int
    comment_id: int
    html_url: str
    body: str
    path: str
    line: int | None = None
    start_line: int | None = None
    original_line: int | None = None
    # Set on a reply into an existing thread and absent on the comment that opened it. GitHub
    # documents it as that opening comment, whichever comment in the thread the reply was typed
    # under, because it keeps a review thread flat.
    in_reply_to_id: int | None = None
    # The review this comment was left as part of. Issue #263 picks a review's own files out of
    # every inline comment on the pull request by it. None where GitHub did not say.
    review_id: int | None = None
    author: Actor | None = None
    created_at: datetime | None = None
    # Everybody who wrote in this reply's thread before it, apart from whoever is replying (issue
    # #231). Never on the webhook, which names only the comment the thread opened with: the mirror
    # fills it in from GitHub's own list of the thread, so a snapshot fresh off a payload carries
    # nobody.
    replying_to: tuple[Actor, ...] = ()

    # Fixed rather than passed in: the rebuild that mends a deleted thread branches on this field,
    # and its other arm reads the pull request as an issue, which GitHub serves happily and which
    # would open a second thread for the same item.
    object_type: ObjectType = field(default=ObjectType.PR, init=False)

    @property
    def note_key(self) -> str:
        return f"review-comment:{self.comment_id}"


@dataclass(frozen=True, slots=True)
class CommitRef:
    """One commit as the compare endpoint describes it, which is everything but the numbers.

    Separate from `Commit` because whether a commit is announced is decided off this alone,
    before anything is spent reading its stats."""

    sha: str
    message: str
    # The GitHub ACCOUNT, resolved from the commit's email address and None when no account holds
    # it. Deliberately not the name written into the commit: that is free text set by
    # `git config user.name`, so anybody who can push could put a colleague's name on their work.
    author: Actor | None
    # More than one parent. A merge itself is announced by nothing: the commits it brings in are
    # each judged on their own terms.
    merge: bool
    # The SHAs right under it, which is how a push tells what the pull request already had from
    # what it brought in (#350). Nothing else reads them.
    parents: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CommitStats:
    additions: int
    deletions: int
    # Counted off the list of files, because GitHub sends no such field on a commit. That list
    # caps at three hundred entries, so a larger commit understates its file count while its
    # additions and deletions stay exact.
    changed_files: int


@dataclass(frozen=True, slots=True)
class CommitRange:
    """What one end of a compare has that the other does not, as GitHub answers it.

    The two heads of a push, or a pull request's base branch and its head (#350).
    """

    # GitHub's own word: "ahead", "behind", "diverged" or "identical". Kept as the word because
    # two of the four mean the branch was rewritten and the caller is the one that says which two.
    status: str
    commits: tuple[CommitRef, ...]
    # GitHub's count, which can exceed the list beside it: the compare endpoint stops listing at
    # two hundred and fifty commits, and counting the list would understate a push that large.
    total: int


@dataclass(frozen=True, slots=True)
class Commit:
    # Where the commit lives, so its line can link to it and to the commits its message names.
    # Issue #186; first, as on every snapshot that carries one.
    repository: RepositorySnapshot
    sha: str
    message: str
    author: Actor | None
    stats: CommitStats

    @property
    def note_key(self) -> str:
        """Keyed on the SHA rather than on the delivery that carried it.

        One delivery carries several commits, so keying on it would let a delivery that posted
        three and then failed turn the other two away for good on the retry.
        """
        return f"commit:{self.sha}"

    @property
    def title(self) -> str:
        return self.message.split("\n", 1)[0].strip()

    @property
    def description(self) -> str:
        _, _, rest = self.message.partition("\n")
        return rest.strip()


@dataclass(frozen=True, slots=True)
class ForcePush:
    """A branch rewritten, named by the commit it pointed at before and the one it points at now.

    Issue #186. A value rather than four arguments because two of them are hashes of one shape, and
    a renderer that took them in order could swap the old head for the new without anything
    noticing; named, a swap is a different word on a different line.
    """

    repository: RepositorySnapshot
    pusher: Actor | None
    before: str
    after: str


# Everything else GitHub can say is neither: `skipped`, `cancelled`, `neutral`, `stale`, and a run
# with no conclusion at all. Three buckets rather than two because this repository's own `Publish`
# job comes back `skipped` on every pull request, and `stale` means GitHub gave up, not the code.
SUCCEEDED = frozenset({"success"})
BROKEN = frozenset({"failure", "timed_out", "action_required"})


@dataclass(frozen=True, slots=True)
class CheckRun:
    """One CI job on one commit, as the checks endpoint describes it."""

    check_run_id: int
    name: str
    # Whether GitHub has finished. Callers test against `completed`; the pending words are a list
    # GitHub can add to.
    status: str
    # GitHub's own word, one of eight; the two frozensets above say which bucket each falls in.
    conclusion: str
    # The job's log page, rendered only for failures.
    html_url: str


@dataclass(frozen=True, slots=True)
class CheckReport:
    """Every check on one commit, once they have all finished.

    The whole commit rather than one suite: a suite is per app, so a repository running GitHub
    Actions beside anything else has several, each completing separately."""

    sha: str
    runs: tuple[CheckRun, ...]

    @property
    def succeeded(self) -> tuple[CheckRun, ...]:
        return tuple(run for run in self.runs if run.conclusion in SUCCEEDED)

    @property
    def broken(self) -> tuple[CheckRun, ...]:
        return tuple(run for run in self.runs if run.conclusion in BROKEN)

    @property
    def other(self) -> tuple[CheckRun, ...]:
        return tuple(run for run in self.runs if run.conclusion not in SUCCEEDED | BROKEN)

    @property
    def total(self) -> int:
        return len(self.runs)

    @property
    def worth_saying(self) -> bool:
        """Whether anything ran at all. Nothing does on a docs-only push through a path filter."""
        return bool(self.succeeded or self.broken)

    @property
    def note_key(self) -> str:
        """Keyed on the set of runs, so a re-run says so and a retry does not.

        The largest id alone is not enough: ids are handed out when a run is CREATED, so a second
        checks app whose runs were created earlier and finish later leaves the largest id where it
        was, finds the claim taken, and is never announced. The count moves when the id does not."""
        return f"checks:{len(self.runs)}:{max((run.check_run_id for run in self.runs), default=0)}"


class ItemNote(Protocol):
    """Something posted into a tracked item's thread that is not its metadata.

    Properties rather than plain attributes, for the reason `TrackedSnapshot` below gives: a
    plain attribute is writable, a frozen dataclass cannot offer one, and all three notes this
    describes are frozen dataclasses. Declared the other way, nothing satisfied it at all.
    """

    @property
    def repository(self) -> RepositorySnapshot: ...
    @property
    def item_number(self) -> int: ...
    @property
    def author(self) -> Actor | None: ...
    @property
    def object_type(self) -> ObjectType: ...
    @property
    def body(self) -> str: ...
    @property
    def html_url(self) -> str: ...
    @property
    def created_at(self) -> datetime | None: ...

    @property
    def replying_to(self) -> tuple[Actor, ...]:
        """Whom this note addresses beyond the people its body names.

        Two kinds ever name anybody: a reply on a diff names whoever wrote in its thread before it
        (issue #231), and a review asking for changes names the people who made the code it is
        about (issue #263). Empty on everything else, and on either of those before the mirror
        has asked GitHub: no webhook says, and the mirror fills it in before it resolves anybody."""
        ...

    @property
    def note_key(self) -> str:
        """What identifies this note, kind included.

        GitHub numbers comments and reviews separately, so two notes can share a number."""
        ...


class TrackedSnapshot(Protocol):
    """What the sync path needs from any GitHub object it mirrors.

    `state` is absent because nothing reads it: everything goes through `display_state`, which
    is what the kinds of item disagree on. `labels` is here, unlike `state`, because a label
    carries a colour as well as a name and `_relabelled` rebuilds the set rather than reading
    it; `label_names` cannot answer for that.
    """

    # Properties rather than plain attributes: a plain attribute is writable, and a frozen
    # dataclass cannot offer a writable member, so nothing would satisfy this protocol at all.
    @property
    def repository(self) -> RepositorySnapshot: ...

    @property
    def github_object_id(self) -> int: ...

    @property
    def number(self) -> int: ...

    @property
    def title(self) -> str: ...

    @property
    def html_url(self) -> str: ...

    @property
    def author(self) -> Actor | None: ...

    @property
    def assignees(self) -> tuple[Actor, ...]: ...

    @property
    def updated_at(self) -> datetime | None: ...

    @property
    def created_at(self) -> datetime | None: ...

    @property
    def action(self) -> str | None: ...

    @property
    def object_type(self) -> ObjectType: ...

    @property
    def closed(self) -> bool: ...

    @property
    def body(self) -> str: ...

    @property
    def label_names(self) -> tuple[str, ...]: ...

    @property
    def display_state(self) -> str: ...

    @property
    def priority(self) -> Priority: ...

    @property
    def labels(self) -> tuple[Label, ...]: ...

    def corrected(self, *, title: str, state: str, html_url: str) -> Self: ...

    def relabelled(self, labels: tuple[Label, ...]) -> Self: ...


# Owner, name, number: how every caller outside this package addresses an item on GitHub.
Fetcher = Callable[[str, str, int], Awaitable[TrackedSnapshot]]
