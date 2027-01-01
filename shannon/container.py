from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from socket import gethostname
from typing import Protocol

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from shannon.commands.board import build_board_command
from shannon.commands.conversations import (
    build_log_conversation_command,
    build_stop_conversation_command,
)
from shannon.commands.labels import build_label_command, build_unlabel_command
from shannon.commands.link import build_link_command
from shannon.commands.link_team import build_link_team_command
from shannon.commands.linked import build_linked_command
from shannon.commands.mentions import build_mentions_command
from shannon.commands.people import (
    build_assign_command,
    build_request_review_command,
    build_unassign_command,
    build_unrequest_review_command,
)
from shannon.commands.refresh import build_refresh_command
from shannon.commands.regenerate import build_regenerate_command
from shannon.commands.register import build_register_command
from shannon.commands.remind import build_remind_command
from shannon.commands.set_channel import build_set_channel_command
from shannon.commands.sync_link import build_issue_command, build_pr_command
from shannon.commands.track import build_track_command
from shannon.commands.unregister import build_unregister_command
from shannon.commands.workflow import build_workflow_commands
from shannon.config import Settings, get_settings
from shannon.db.poll_lead import PollLead
from shannon.db.session import build_engine, build_sessionmaker
from shannon.db.stores.muted_members import MutedMemberStore
from shannon.db.stores.team_links import TeamLinkStore
from shannon.db.stores.thread_pointers import ThreadPointerStore
from shannon.db.stores.tracked_items import TrackedItemStore
from shannon.discord_bot.formatting import (
    format_assignee_ping,
    format_back_to_draft,
    format_base_change,
    format_check_results,
    format_comment,
    format_commit,
    format_commits_left,
    format_dismissal,
    format_everyone_approved,
    format_force_push,
    format_label_change,
    format_merged_here,
    format_ready_for_review,
    format_review,
    format_review_comment,
    format_reviewer_ping,
    format_stack_change,
    format_stack_note,
    format_state_change,
    format_team_ping,
)
from shannon.discord_bot.permissions import MemberTiers, PermissionGate
from shannon.discord_bot.roles import ConfiguredRoles
from shannon.discord_bot.slash import Installable
from shannon.discord_bot.threads import ThreadGateway
from shannon.domain.enums import ActorRole, ObjectType
from shannon.domain.models import Fetcher, ItemNote, TrackedSnapshot
from shannon.github.client import GitHubClient, HttpGitHubClient
from shannon.github.installations import InstallationTokens
from shannon.github.projects import HttpProjectBoards, ReadsJson, WritesJson
from shannon.github.transport import GitHubTransport, reads_cut_off_after
from shannon.github.webhooks.checks import heads_a_pull_request, parse_check_suite_event
from shannon.github.webhooks.comments import parse_comment_event
from shannon.github.webhooks.issues import parse_issue_event
from shannon.github.webhooks.pull_request import parse_pull_request_event
from shannon.github.webhooks.review_comments import parse_review_comment_event
from shannon.github.webhooks.reviews import parse_dismissal_event, parse_review_event
from shannon.github.webhooks.router import EventRouter
from shannon.services.access import GitHubAccess
from shannon.services.board_credentials import BoardCredentials
from shannon.services.boards import BoardColumns, BoardLinkingService, OwnerBoards
from shannon.services.changes_requested import ChangesRequested
from shannon.services.channels import ChannelMappingService
from shannon.services.checks import CheckSuiteAnnouncer, build_check_suite_handler
from shannon.services.delivery.queue import WebhookDeliveryQueue
from shannon.services.delivery.side_by_side import DeliveryWorkers
from shannon.services.delivery.worker import DeliveryWorker, WorkerSettings
from shannon.services.dismissals import DismissalLine, build_review_handler
from shannon.services.installations import (
    InstallationDirectory,
    build_installation_handler,
)
from shannon.services.landed import LandedBelow
from shannon.services.linking import TeamLinkingService, UserLinkingService
from shannon.services.mentions import MentionPreferences
from shannon.services.notes import ItemNoteMirror, build_note_handler
from shannon.services.people import ItemPeople
from shannon.services.projects import ProjectPoller
from shannon.services.registration import RepositoryRegistrationService
from shannon.services.reminders.book import ReminderBook
from shannon.services.reminders.send import ReminderSender
from shannon.services.review_threads import ReviewThreads
from shannon.services.reviews import (
    EveryoneApprovedLine,
    ReviewRequestLedger,
    is_worth_a_message,
)
from shannon.services.sync.announcements import AnnouncesInThread, Arrival, ClaimedLine
from shannon.services.sync.commit_lines import CommitLine
from shannon.services.sync.draft_cards import ReadsBoards
from shannon.services.sync.draft_lines import DRAFTED, READY, DraftSwitchLine
from shannon.services.sync.items import (
    ItemKind,
    ItemSyncService,
    Notifier,
    build_item_handler,
    build_item_sync,
)
from shannon.services.sync.label_lines import LabelLine
from shannon.services.sync.manual import build_issue_link_sync, build_pull_request_link_sync
from shannon.services.sync.notifications import ActorNotifier
from shannon.services.sync.one_at_a_time import LOCK_WAIT_SECONDS
from shannon.services.sync.policies import (
    IssuePolicy,
    PullRequestPolicy,
    TicketPolicy,
    channel_fallbacks,
)
from shannon.services.sync.refresh import RepositoryRefresh
from shannon.services.sync.regenerate import ItemRegeneration
from shannon.services.sync.relocation import ThreadRelocation
from shannon.services.sync.shutting import KeepsThreadsShut
from shannon.services.sync.stacks import (
    REDRAW_FETCH_SECONDS,
    REDRAW_ITEM_WAIT_SECONDS,
    REDRAW_SHARE,
    StackLine,
    StackLock,
)
from shannon.services.sync.state_lines import StateLine
from shannon.services.tier_grants import GitHubTierGrants
from shannon.services.tracking import ThreadTracking
from shannon.services.transcripts.flush import TranscriptFlusher
from shannon.services.transcripts.lines import not_a_transcript
from shannon.services.transcripts.log import ConversationLog
from shannon.services.transcripts.publish import TranscriptPublisher
from shannon.services.unregistration import RepositoryUnregistrationService
from shannon.services.verification import (
    BOARD_SCOPE,
    DISCORD_SCOPE,
    GitHubIdentityVerification,
    OAuthClient,
)
from shannon.services.workflow import ItemWorkflow, build_item_workflow

logger = logging.getLogger(__name__)


class Closes(Protocol):
    """Something holding a socket that shutdown has to let go of."""

    async def aclose(self) -> None: ...


class BoardTransport(ReadsJson, WritesJson, Protocol):
    """What a test hands the board reader in place of GitHub: its reads and its one write.

    Issue #271. In production the reads go through the transport the App's own client shares and
    the write through that transport's token-less view, two objects over one connection. A stand-in
    answers both, and this is where the two halves are asked of one object, so it is declared here.
    """


@dataclass(slots=True)
class Container:
    """What the running process holds on to.

    Only the pieces somebody outside the wiring asks for by name. The rest of what
    `build_container` assembles stays local to it, so this does not grow a field per
    collaborator and nothing can reach past the seam to a service it was not given.
    """

    settings: Settings
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]
    github: GitHubClient
    queue: WebhookDeliveryQueue
    # The first of the workers below, for whoever takes one delivery through by hand.
    worker: DeliveryWorker
    # All of them, which is what the process starts and stops. Issue #215.
    workers: DeliveryWorkers
    poller: ProjectPoller
    event_router: EventRouter
    pr_sync: ItemSyncService
    issue_sync: ItemSyncService
    # Held because the process has to fill its set before the gateway connects, and has to start
    # and stop the task that publishes what it holds. Issue #103.
    conversations: ConversationLog
    flusher: TranscriptFlusher
    # Held so the process can start it once the gateway is up, and stop it. Issue #229.
    reminders: ReminderSender
    commands: tuple[Installable, ...]
    # Opened in `build_container` and reachable from nowhere else, so this is the only
    # thing that can close them: the App's own HTTP client, and the transport the API client
    # and the board reader share, which is built whether or not card writes are on. Issue #271. The
    # connection the poller leads on too, which it lets go of itself when it is stopped (#214).
    # Kept apart from `github` because that one may be a fake with nothing to close.
    also_opened: tuple[Closes, ...]
    # Held so the three OAuth routes can reach it. They are the one place in this project that is
    # entered from outside rather than called, so they read their collaborator off app state
    # rather than being handed one.
    verification: GitHubIdentityVerification | None = None

    async def forget_channel(self, channel_id: int) -> None:
        """Let go of every thread that was in a channel Discord says has gone.

        The companion to `forget_thread`, for the deletions Discord does not report one by one.
        It reports a thread deleted with its channel only while discord.py still has that thread
        cached, and it drops one the moment the thread archives, so the quiet threads are
        announced by nothing. A draft card parked in a column nobody touches is exactly that, and
        it has no webhook to rebuild it either.

        Silent about a channel holding nothing of ours, which is most of the ones Discord reports,
        but for a warning about a logged thread Discord will not say the channel of.
        """
        async with self.sessionmaker() as session, session.begin():
            forgotten = await ThreadPointerStore(session).forget_channel(channel_id)
        if forgotten:
            logger.info(
                "channel %s was deleted, so %s tracked items let go of their threads",
                channel_id,
                len(forgotten),
            )
        # Whatever was being logged in those threads has nowhere left to be said, so it stops
        # being logged rather than staying armed against a thread that is gone. Issue #103. By
        # channel, not by the items cleared above: a conversation stays on the thread it began in
        # when a relocation moves its item to another channel. Issue #306.
        await self.conversations.forget_channel(channel_id)

    async def forget_thread(self, thread_id: int) -> None:
        """Let go of a thread somebody deleted in Discord.

        Handed to the client so the gateway can say so, rather than every path finding out by
        being refused. A draft card never finds out at all: nothing but the poller visits one,
        and the poller decides from timestamps and a stored pointer without asking Discord, so a
        card parked in a column nobody touches again is mirrored nowhere for good.

        Silent about a thread that is not one of ours, which is most of the ones Discord reports.
        """
        # Whatever was being published out of it stops, issue #103. Before the item lookup: a
        # conversation keeps the thread it started in after its item moves on, so no item may
        # point at this thread any more.
        await self.conversations.forget_threads([thread_id])
        async with self.sessionmaker() as session, session.begin():
            item = await TrackedItemStore(session).get_by_thread(thread_id)
            if item is None:
                return
            await ThreadPointerStore(session).forget_thread(item.id, dead_thread_id=thread_id)
            tracked_item_id = item.id
        logger.info(
            "thread %s was deleted, so tracked item %s lets go of it", thread_id, tracked_item_id
        )

    async def aclose(self) -> None:
        """Close what was opened.

        Engine disposal sits in the finally: an HTTP client that throws on the way out must not
        take the database pool with it. `aclose` is looked up because GitHubClient does not
        declare it, and fakes standing in for the real client have nothing to close.

        One that raises still strands the ones after it, which is the shape this already had.
        That matters little at shutdown and a great deal to anything building containers in a
        loop, which is the only place the leak was ever visible.
        """
        try:
            for opened in (self.github, *self.also_opened):
                closer = getattr(opened, "aclose", None)
                if closer is not None:
                    await closer()
        finally:
            await self.engine.dispose()


@dataclass(frozen=True, slots=True)
class _Notifiers:
    """Every notifier behind the one seam the sync path has for notifying.

    A pull request tells three different people three different things off three different tables:
    a reviewer, a review team, and since issue #105 an assignee. Composing them here keeps
    `ItemSyncService` asking one thing one question, which is what let the second and then the
    third be added without touching it at all.

    A pair until the third arrived, and that is the whole reason it is a tuple now.
    """

    notifiers: tuple[Notifier, ...]

    async def notify(
        self,
        *,
        tracked_item_id: int,
        thread_id: int,
        guild_id: int,
        the_block_pinged: bool,
        the_thread_wants_them: bool,
    ) -> tuple[str, ...]:
        told: list[str] = []
        for notifier in self.notifiers:
            told.extend(
                await notifier.notify(
                    tracked_item_id=tracked_item_id,
                    thread_id=thread_id,
                    guild_id=guild_id,
                    the_block_pinged=the_block_pinged,
                    the_thread_wants_them=the_thread_wants_them,
                )
            )
        return tuple(told)


def _notifying(*notifiers: Notifier) -> Notifier:
    return _Notifiers(notifiers)


@dataclass(frozen=True, slots=True)
class _EveryAnnouncer:
    """Every announcer behind the one seam the item handler has for saying something.

    The same shape `_notifying` above gives the notifiers, and for the same reason: which lines a
    thread gets is a wiring decision, and the handler that runs them should not grow a parameter
    for each. Another line is a longer tuple here and no edit to `items.py`.

    Order is a behaviour since issue #289. The stack line answers actions the others answer too,
    and runs last: on a `closed` delivery the closing header comes first and what it did to the
    stack after it, and a GitHub outage in the stack read cannot cost anybody a line that rings
    them. Every other line still answers only actions no other one does.
    """

    announcers: tuple[AnnouncesInThread, ...]

    async def say(self, arrival: Arrival) -> None:
        for announcer in self.announcers:
            await announcer.say(arrival)


def _every(*announcers: AnnouncesInThread) -> AnnouncesInThread:
    return _EveryAnnouncer(announcers)


@dataclass(frozen=True, slots=True)
class _Shared:
    """What the commands are built from, whatever they do: the database, GitHub, and two checks.

    The services `_commands` builds are handed the database and GitHub. `gate` is the tier a
    command needs in Discord, which every command but two is handed, and `access` is what the
    person running one may do on GitHub. Issue #209: grouped so `_commands` takes its eighteen
    collaborators as three groups and the conversation log, rather than one argument each.
    """

    sessionmaker: async_sessionmaker[AsyncSession]
    github: GitHubClient
    gate: PermissionGate
    access: GitHubAccess


@dataclass(frozen=True, slots=True)
class _ItemPaths:
    """What acts on items and their threads.

    One item for most of these. `refresh` sweeps a whole repository, and `relocation` moves the
    threads a changed channel mapping left behind.
    """

    workflow: ItemWorkflow
    pr_sync: ItemSyncService
    issue_sync: ItemSyncService
    refresh: RepositoryRefresh
    regenerate: ItemRegeneration
    relocation: ThreadRelocation
    people: ItemPeople
    # The columns of a linked board, which the workflow commands offer as statuses.
    board_columns: BoardColumns


@dataclass(frozen=True, slots=True)
class _Identities:
    """Who is who: the App's installations, the accounts members linked, and the boards linked.

    `verification` hands out every one-time link and follows it, so it sits with what those
    links write: a `user_links` row through `links`, and a board through `boards` and
    `board_credentials`.
    """

    installations: InstallationTokens
    verification: GitHubIdentityVerification
    links: UserLinkingService
    boards: BoardLinkingService
    board_credentials: BoardCredentials


def _sync_services(
    sessionmaker: async_sessionmaker[AsyncSession], threads: ThreadGateway
) -> tuple[ItemSyncService, ItemSyncService]:
    """One service per object type, differing only in policy and who gets pinged.

    Pull requests ping the reviewers they ask for, issues ping their assignees. Everything else
    about the two paths is shared, which is what keeps them from drifting.
    """
    return (
        build_item_sync(
            sessionmaker,
            threads,
            PullRequestPolicy(),
            _notifying(
                ActorNotifier(
                    sessionmaker,
                    threads,
                    role=ActorRole.REVIEWER,
                    render=format_reviewer_ping,
                    # So the line names somebody who ran `/mentions off` without ringing them.
                    muted=MutedMemberStore,
                ),
                # Issue #105. A pull request has an assignee list as well as a reviewer one, and
                # nothing told the people on it: the block names them, and every block after the
                # first is an edit, which Discord does not notify. So assigning somebody to a pull
                # request reached them nowhere at all.
                #
                # Migration 0021 is what makes this safe to switch on. Every `ASSIGNEE` row on a
                # pull request predates this notifier and therefore has no `notified_at`, and
                # `claim_notifications` asks nothing else, so without the stamp the next delivery
                # on each open pull request would ping everybody already assigned to it.
                ActorNotifier(
                    sessionmaker,
                    threads,
                    role=ActorRole.ASSIGNEE,
                    render=format_assignee_ping,
                    muted=MutedMemberStore,
                ),
                ActorNotifier(
                    sessionmaker,
                    threads,
                    role=ActorRole.REVIEWER_TEAM,
                    render=format_team_ping,
                    mentions=TeamLinkStore,
                    # The one notifier the block does not stand in for. A team is named in the
                    # block as plain text and never looked up, so the block reaches nobody on
                    # its behalf, and silencing this beside the others would stop a team ever
                    # being told a review was asked of it.
                    the_block_pings_them=False,
                    # And no `muted=`, because this one's ids are roles rather than accounts. A
                    # member cannot opt out of a role ping at all: Discord rings everybody who
                    # holds it. Filtering them would have been harmless rather than wrong, since
                    # a snowflake is unique across entity types so no role id could be sitting in
                    # `muted_members`, and it is left off so nobody has to work that out.
                ),
            ),
        ),
        build_item_sync(
            sessionmaker,
            threads,
            IssuePolicy(),
            ActorNotifier(
                sessionmaker,
                threads,
                role=ActorRole.ASSIGNEE,
                render=format_assignee_ping,
                muted=MutedMemberStore,
            ),
        ),
    )


def _event_router(
    sessionmaker: async_sessionmaker[AsyncSession],
    threads: ThreadGateway,
    github: GitHubClient,
    pr_sync: ItemSyncService,
    issue_sync: ItemSyncService,
    *,
    thread_read_within: timedelta,
    delivery_within: timedelta,
    regenerate: ItemRegeneration,
) -> EventRouter:
    """Which GitHub events reach which handler.

    A submitted review is the only note that means something beyond its own text, so it carries
    the ledger that closes the request it answers.
    """

    async def rebuild(note: ItemNote) -> None:
        """Read the item from GitHub and put it through the ordinary sync, which opens a thread.

        Wired in for one case: a note that finds its thread deleted. Nothing else on the note
        path can mend that, because only a sync has the channel and the metadata to build a
        thread with, and a comment is not an item event. Without this the note that discovers
        the deletion is lost, and so is every one after it until an unrelated item event happens
        to arrive.

        The rarest of the note path's calls to GitHub. It fires when a thread has actually gone
        rather than on every comment, though a review round gives it more chances to: every
        inline comment on an item whose thread is missing arrives here, and only the first of them
        spends a call, because the ones behind it find the thread that one built. The others
        are deliberate and ordinary: a reply on a diff asks who it answers before it is posted
        (issue #231), a review asking for changes asks who made the files it is about before it is
        (#263), and an approval asks whether everybody has approved after it is (#155).
        """
        owner, _, name = note.repository.full_name.partition("/")
        if note.object_type is ObjectType.PR:
            await pr_sync.sync(await github.get_pull_request(owner, name, note.item_number))
        else:
            await issue_sync.sync(await github.get_issue(owner, name, note.item_number))

    # Everything that posts into a thread gets one of these, because posting is what reopens a
    # thread: Discord takes no message into an archived one, so a comment on a closed issue and
    # the closing header itself both leave the thread open behind them unless it is shut again.
    shut_again = KeepsThreadsShut(sessionmaker, threads)
    # One for the CI result and the review asking for changes, so what GitHub listed for a merged
    # layer is read once between them. Issue #349.
    landed = LandedBelow(sessionmaker, github)

    comments = ItemNoteMirror(
        sessionmaker,
        threads,
        render=format_comment,
        rebuild=rebuild,
        shut_again=shut_again,
        # The comment this bot posts when it publishes a Discord conversation comes straight back
        # as an `issue_comment` delivery, and without this it would be mirrored into the very
        # thread it was transcribed from. Issue #103, and the one place in this project where the
        # echo everything else relies on has to be refused instead.
        worth_posting=not_a_transcript,
    )
    reviews = ItemNoteMirror(
        sessionmaker,
        threads,
        render=format_review,
        rebuild=rebuild,
        shut_again=shut_again,
        # A review carrying nothing but inline comments is GitHub's wrapper around them rather
        # than something somebody said. The comments mirror above declines a note too, for a
        # different reason: that one is about a note this bot wrote, this one is about a note
        # GitHub manufactured.
        worth_posting=is_worth_a_message,
        # Issue #263. A review asking for changes is addressed to whoever has to make them, and
        # who made the files it is about is a read from GitHub, the same kind of read the inline
        # mirror below makes for who a reply answers. Every other review asks it nothing. Its
        # own instance with its own held histories, and the same share of the delivery's time.
        answering=ChangesRequested(github, landed=landed, read_within=thread_read_within).answering,
    )
    # Its own mirror rather than a branch inside the comments one, because what differs is what
    # this class takes injected: the renderer, and the read of who a reply answers (issue #231),
    # which only a note on a diff can need and no other note may pay for. The reviews mirror above
    # takes a read too, but a different one: who made what a review asks changes on (#263).
    review_comments = ItemNoteMirror(
        sessionmaker,
        threads,
        render=format_review_comment,
        rebuild=rebuild,
        shut_again=shut_again,
        answering=ReviewThreads(github, read_within=thread_read_within).answering,
    )

    router = EventRouter()
    # One of each for both kinds of item, because a label moves the same way on either and so
    # does a close. Given to the item handlers rather than to the sync service: the sync runs for
    # commands and the board as well, and neither of those has a delivery to announce.
    #
    # The commit line is last but one because it reads GitHub on a `synchronize` (unless its
    # thread has commits off), which lets it take a delivery down for a reason outside this
    # process. The stack line is last for the same reason: it reads the stack from GitHub on
    # `synchronize` and `closed` too, so whether GitHub answers never decides whether the lines
    # above it, which ring people, were said. The approval line reads GitHub too, but here only
    # on `review_request_removed`, and it rings people, so it sits above.
    #
    # It goes to the issue handler as well, and does nothing there: an issue has no `synchronize`
    # action, which is the first thing it checks. The ready line is in the same position for the
    # same reason, and checks the same thing first.
    # Issue #155. Built once and hung off both routes: an approval and a dismissal arrive on the
    # review one and a withdrawn request on this one, and they share the claim on a round of
    # approvals, so whichever moment comes later in one finds it taken.
    approved = EveryoneApprovedLine(
        sessionmaker,
        threads,
        github=github,
        render=format_everyone_approved,
        shut_again=shut_again,
    )
    announce = _every(
        LabelLine(sessionmaker, threads, render=format_label_change, shut_again=shut_again),
        StateLine(sessionmaker, threads, render=format_state_change, shut_again=shut_again),
        # Issue #132. Above the commit line for the reason the commit line is last: this one
        # rings people, and whether GitHub is reachable should not decide whether the reviewers
        # were told. Its claim is spent by the time a later failure retries the delivery, so the
        # retry finds it said and stays quiet.
        DraftSwitchLine(
            sessionmaker,
            threads,
            half=READY,
            render=format_ready_for_review,
            shut_again=shut_again,
        ),
        # Issue #140, and the same class built a second time rather than a branch inside the
        # first, which is the bargain `ItemNoteMirror` above strikes for the same reason: the
        # words, the key and the treatment of teams are all this differs by, and all three are
        # what it takes injected. The two actions are disjoint, so at most one ever speaks.
        DraftSwitchLine(
            sessionmaker,
            threads,
            half=DRAFTED,
            render=format_back_to_draft,
            shut_again=shut_again,
        ),
        # Withdrawing the last outstanding request is another moment every remaining review
        # is an approval, and no review is coming to notice it. Above the commit line for the
        # reason the draft switch is: this one rings people, and whether GitHub is reachable
        # should not decide whether they were told.
        approved,
        CommitLine(
            sessionmaker,
            threads,
            github,
            render=format_commit,
            rewritten=format_force_push,
            left=format_commits_left,
            shut_again=shut_again,
        ),
        # Issue #289. Last of all: it reads GitHub on every lifecycle action of a stacked pull
        # request, and for the redraws owed, so an outage there must not decide whether anybody was
        # rung, and on `closed` the closing header above should come before what the close did to
        # the stack. It rings nobody itself. Its redraws go through `/regenerate`'s own sync, which
        # has no notifier.
        _stack_line(
            sessionmaker,
            ClaimedLine(sessionmaker, threads, shut_again),
            github,
            regenerate,
            delivery_within=delivery_within,
        ),
    )
    router.register(
        "pull_request", build_item_handler(pr_sync, parse_pull_request_event, announce=announce)
    )
    router.register("issues", build_item_handler(issue_sync, parse_issue_event, announce=announce))
    router.register("issue_comment", build_note_handler(comments, parse_comment_event))
    # Not about an item at all. These say what this bot is ABLE to see, and they are what keeps
    # the account-to-installation map current without anybody typing an id anywhere.
    installations = build_installation_handler(sessionmaker)
    router.register("installation", installations)
    router.register("installation_repositories", installations)
    router.register(
        "pull_request_review",
        build_review_handler(
            build_note_handler(
                reviews,
                parse_review_event,
                then=ReviewRequestLedger(sessionmaker).fulfilled,
                # Issue #155, and on the far side of the post from the ledger above. Which side a
                # hook goes on is decided by what it is: closing a request is database work and
                # must not be made to depend on GitHub, while a round-up read as being about the
                # approval it counts has to land underneath it.
                after=approved.after_a_review,
            ),
            # Issue #348. Beside the mirror rather than a hook on it, because a dismissal is not
            # a note: neither the mirror nor the ledger may see one.
            DismissalLine(
                sessionmaker,
                ClaimedLine(sessionmaker, threads, shut_again),
                github,
                render=format_dismissal,
                approved=approved.after_a_dismissal,
                read_within=thread_read_within,
            ),
            parse_dismissal_event,
        ),
    )
    # No ledger on this one. The review wrapping these is what closes the request they answer,
    # and GitHub sends that wrapper whether or not anybody pressed a button to make it.
    router.register(
        "pull_request_review_comment",
        build_note_handler(review_comments, parse_review_comment_event),
    )
    # Not an announcer, though it says one line and claims it like one. An announcer hangs off an
    # item delivery and is handed the thread it is about; a check suite is its own delivery and
    # has to find the thread itself, which is the note mirror's shape rather than the tag line's.
    router.register(
        "check_suite",
        build_check_suite_handler(
            CheckSuiteAnnouncer(
                sessionmaker,
                threads,
                github,
                landed=landed,
                render=format_check_results,
                shut_again=shut_again,
            ),
            parse_check_suite_event,
        ),
        # GitHub sends one of these for every branch running CI, and nothing here can
        # turn a bare commit into a tracked item. Declined at the route rather than
        # dropped by the parser, so a suite nothing could act on is never a row.
        worth_recording=heads_a_pull_request,
    )
    return router


def _refresh(
    sessionmaker: async_sessionmaker[AsyncSession],
    github: GitHubClient,
    threads: ThreadGateway,
    boards: ReadsBoards,
) -> RepositoryRefresh:
    """The refresh path's own sync services: no notifier, no allow-list, and quiet threads put back.

    A refresh mirrors a backlog, and everybody on it was asked when their item was opened, often
    months ago. Built without a notifier rather than told not to ping: there is nothing to fire,
    so no later edit to the sync path can make one fire, and nothing about being silent is a rule
    somebody has to keep reading.

    `notifies=False` rather than mentions off, since issue #185. Every thread this OPENS is a
    first block, which is posted, and a posted block notifies everybody it mentions - so these
    used to name people in plain text. Now the block names linked people as real mentions, the
    way `/regenerate` does, and reaches Discord with an empty allow-list that rings none of them.
    The invariant `_regenerate` describes holds here too: the block never builds a role mention.

    `rearchives=True` because a refresh redraws every open item's thread, and writing to a thread
    Discord archived for going quiet wakes it. Left awake, one run would fill the channel's thread
    list with everything nobody has touched in a week, so each is archived again once its block is
    in. Nothing else that writes does this: a delivery or a command in a thread is activity.

    Three more services is three more constructor calls. Each holds a sessionmaker, a stateless
    lock, the one thread gateway, a stateless binding and a stateless policy: no connection, no
    task, no cache. The poller pays the same for its own ticket sync, further down.

    `boards` is the SAME reader the poller and the pickers get, on purpose. It caches a board's
    field ids and an owner's kind per owner and number, so a command sharing it usually finds the
    cache warm and spends one GET rather than three.
    """
    return RepositoryRefresh(
        sessionmaker,
        github,
        boards,
        # An empty allow-list, because every thread this opens is a FIRST one and a first block
        # is posted. Twenty-five of them in a run would otherwise notify everybody on all
        # twenty-five about a backlog that has been sitting there.
        pull_requests=build_item_sync(
            sessionmaker, threads, PullRequestPolicy(), notifies=False, rearchives=True
        ),
        issues=build_item_sync(
            sessionmaker, threads, IssuePolicy(), notifies=False, rearchives=True
        ),
        # The same for tickets, though a draft card names nobody today and a refresh only ever
        # opens one. It is here so the three read alike, and so a card that one day carries an
        # assignee cannot start notifying a backlog by inheriting a default.
        tickets=build_item_sync(
            sessionmaker, threads, TicketPolicy(), notifies=False, rearchives=True
        ),
    )


def _regenerate(
    sessionmaker: async_sessionmaker[AsyncSession],
    github: GitHubClient,
    threads: ThreadGateway,
    *,
    lock_wait: float = LOCK_WAIT_SECONDS,
    rearchives: bool = False,
    fetch_within: float | None = None,
) -> ItemRegeneration:
    """The redraw path's own sync services: no notifier, and no allow-list.

    Mentions ON, deliberately, and that is the fix rather than a detail. A thread opened by
    `/refresh` before issue #185 was rendered without them, and so is any thread opened to replace
    one somebody deleted, so somebody who linked afterwards stays plain text until something
    redraws it. This is what puts them back for a closed item, which `/refresh` never redraws.

    Silent twice over, by construction rather than by rule. No notifier, so there is nothing to
    fire. And `notifies=False`, so the block's live mentions reach Discord with an empty
    allow-list and ring nobody even on the one path that POSTS the block rather than editing it,
    which is a metadata message somebody deleted.

    One invariant that guarantee leans on and does not own: `_may_notify` sets only `users`, so
    `roles` stays whatever the client allows, which is everything. This is safe because the
    metadata block never builds a role mention - teams are named plainly and never looked up in
    the mention map. Anybody adding one to the block has to deal with this. That stays true since
    issue #259, which made the names a description writes into user mentions: a team it writes
    is left as written, so the description carries user mentions and still never a role mention.
    """
    return ItemRegeneration(
        sessionmaker,
        {
            ObjectType.PR: ItemKind(
                fetch=_within(github.get_pull_request, fetch_within),
                sync=build_item_sync(
                    sessionmaker,
                    threads,
                    PullRequestPolicy(),
                    notifies=False,
                    lock_wait=lock_wait,
                    rearchives=rearchives,
                ),
            ),
            ObjectType.ISSUE: ItemKind(
                fetch=_within(github.get_issue, fetch_within),
                sync=build_item_sync(
                    sessionmaker,
                    threads,
                    IssuePolicy(),
                    notifies=False,
                    lock_wait=lock_wait,
                    rearchives=rearchives,
                ),
            ),
        },
    )


def _within(fetch: Fetcher, seconds: float | None) -> Fetcher:
    """A read from GitHub over within `seconds`, a token mint's included.

    Its HTTP calls and any wait behind another token mint are cut off (`reads_cut_off_after`),
    never the installation map's queries or writes in Postgres, so no cancel lands in a query. A
    read cut off raises `GitHubUnavailableError`. None leaves the read to the transport's own
    timeouts.
    """
    if seconds is None:
        return fetch

    async def bounded(owner: str, name: str, number: int) -> TrackedSnapshot:
        with reads_cut_off_after(seconds):
            return await fetch(owner, name, number)

    return bounded


def _stack_redraws(
    sessionmaker: async_sessionmaker[AsyncSession], github: GitHubClient, threads: ThreadGateway
) -> ItemRegeneration:
    """The stack line's redraws: `/regenerate`'s silent syncs, fitted to a slice of one delivery.

    Each waits only a moment for an item somebody else is writing, and its read from GitHub is
    cut off at `REDRAW_FETCH_SECONDS`, so `REDRAW_ROOM_SECONDS` is room enough to start one. They
    put a thread Discord archived for going quiet back to sleep, as `/refresh` does: a sibling
    redrawn because its stack moved has had no activity of its own.
    """
    return _regenerate(
        sessionmaker,
        github,
        threads,
        lock_wait=REDRAW_ITEM_WAIT_SECONDS,
        rearchives=True,
        fetch_within=REDRAW_FETCH_SECONDS,
    )


def _stack_line(
    sessionmaker: async_sessionmaker[AsyncSession],
    line: ClaimedLine,
    github: GitHubClient,
    regenerate: ItemRegeneration,
    *,
    delivery_within: timedelta,
) -> StackLine:
    """The stack line, with its redraws given `REDRAW_SHARE` of the delivery's budget: the stack's
    own read, the lines and the writes come first, and redraws are what can be left for a later
    delivery. Never past the budget's end, which it is told too."""
    return StackLine(
        sessionmaker,
        line,
        github,
        lock=StackLock(sessionmaker),
        redraw=regenerate,
        render=format_stack_change,
        render_note=format_stack_note,
        render_base=format_base_change,
        render_merge=format_merged_here,
        redraw_within=delivery_within * REDRAW_SHARE,
        delivery_within=delivery_within,
    )


def _relocation(
    sessionmaker: async_sessionmaker[AsyncSession], github: GitHubClient, threads: ThreadGateway
) -> ThreadRelocation:
    """The relocation path's own sync services: built to relocate, and built without a notifier.

    Both halves are properties of the object rather than arguments to a call, for the same reason
    the refresh path's are. A binding that cannot relocate cannot be talked into it by a later
    edit, which is what keeps a webhook delivery from moving a thread and leaving the old one open
    with nothing said in it; and a service with no notifier cannot ping a backlog of reviewers
    because their threads were rehoused.

    Tickets are deliberately absent. A draft board card has no endpoint to fetch it by number, so
    it takes the other route: its pointer is let go of and the poller opens the replacement.
    """
    return ThreadRelocation(
        sessionmaker,
        threads,
        kinds={
            # Built with mentions, and it still pings nobody. Every thread this opens replaces
            # one, and a replacement gets the block with the people named in plain text; the
            # threads it only rewrites are edits, which notify nobody either way. Turning them
            # off here as well would give one outcome two owners, and a later edit could undo
            # the one that matters while the tests went on passing on the other.
            ObjectType.PR: ItemKind(
                sync=build_item_sync(sessionmaker, threads, PullRequestPolicy(), relocates=True),
                fetch=github.get_pull_request,
            ),
            ObjectType.ISSUE: ItemKind(
                sync=build_item_sync(sessionmaker, threads, IssuePolicy(), relocates=True),
                fetch=github.get_issue,
            ),
        },
    )


def _people(
    sessionmaker: async_sessionmaker[AsyncSession],
    github: GitHubClient,
    verification: GitHubIdentityVerification,
    *,
    require_proved: bool,
) -> ItemPeople:
    """Putting a person on an item, with a reader per kind and nothing that renders.

    No sync service and no thread gateway, unlike every other builder here, and that absence is
    the design. This writes to GitHub and stops; GitHub's own delivery comes back and the ordinary
    mirror does the rest, so anything that could touch a thread would only be a way to do it twice.

    The verification is here because this is the one path that acts on GitHub as a particular
    person, so it is the one place that has any business asking whether anybody vouched for the
    link it is about to act on.
    """
    return ItemPeople(
        sessionmaker,
        github,
        {
            ObjectType.PR: lambda owner, name, number: github.get_pull_request(owner, name, number),
            ObjectType.ISSUE: lambda owner, name, number: github.get_issue(owner, name, number),
        },
        verification,
        require_proved=require_proved,
    )


def _commands(
    shared: _Shared,
    items: _ItemPaths,
    identities: _Identities,
    conversations: ConversationLog,
    *,
    capturing: bool,
) -> tuple[Installable, ...]:
    """Every slash command the bot installs.

    A command missing from here is one that silently stops existing in Discord, so the tuple is
    built once at wiring time rather than assembled on demand.
    """
    sessionmaker, github, gate, access = (
        shared.sessionmaker,
        shared.github,
        shared.gate,
        shared.access,
    )
    verification = identities.verification
    workflow = items.workflow
    return (
        build_register_command(
            RepositoryRegistrationService(sessionmaker, github, identities.installations),
            verification,
            gate,
        ),
        build_unregister_command(
            RepositoryUnregistrationService(sessionmaker, github), verification, gate
        ),
        build_set_channel_command(
            ChannelMappingService(sessionmaker, channel_fallbacks()), items.relocation, gate
        ),
        # One command for a board, with five halves, since issue #201. It is gated on all but one
        # of them - withdrawing your own authorisation takes no tier - so it keeps its `gate`, and
        # `/linked` and `/mentions` below are the only commands with none.
        build_board_command(identities.boards, verification, identities.board_credentials, gate),
        build_pr_command(build_pull_request_link_sync(sessionmaker, github, items.pr_sync), gate),
        build_issue_command(build_issue_link_sync(sessionmaker, github, items.issue_sync), gate),
        build_refresh_command(items.refresh, gate),
        build_regenerate_command(items.regenerate, gate),
        # Which kinds of line the thread it is run in gets. Issue #163.
        build_track_command(ThreadTracking(sessionmaker), gate),
        build_link_command(verification, gate),
        build_link_team_command(TeamLinkingService(sessionmaker, github), gate),
        # The two with no gate at all, which is visible at a glance and is the point: each is
        # about whoever runs it. See `_permissions.UNGATED`.
        # `/linked` reads back through the service a followed link binds with, which was handed
        # in here unused from issue #144 until something asked about a link, and asks the
        # verification service only whether `/link` can run here at all. Issue #232.
        build_linked_command(identities.links, verification),
        build_mentions_command(MentionPreferences(sessionmaker)),
        # Gated on one of its halves, as `/link` is: reminding yourself takes no role, reminding
        # somebody else does.
        build_remind_command(ReminderBook(sessionmaker), gate),
        # The four that write a PERSON to GitHub rather than a label: a pair for assignees and a
        # pair for reviewers. All four are given the same service, and each command picks its own
        # role by the method it calls, so the service never guesses one from the thread. #267.
        build_assign_command(items.people, gate, access),
        build_unassign_command(items.people, gate, access),
        build_request_review_command(items.people, gate, access),
        build_unrequest_review_command(items.people, gate, access),
        # The workflow service twice over, behind two narrow protocols: one that may move a
        # label and one that may only suggest a name. The picker is asked on every keystroke by
        # somebody who has not run anything yet, so it holds the handle that cannot write.
        build_label_command(workflow, gate, access, workflow),
        build_unlabel_command(workflow, gate, access, workflow),
        # Only the start is told whether this deployment can read messages. Turning capture off
        # where it used to be on leaves conversations open, and somebody in one of those threads
        # has been told logging is on, so stopping has to keep working.
        build_log_conversation_command(conversations, gate, access, capturing=capturing),
        build_stop_conversation_command(conversations, gate),
        *build_workflow_commands(workflow, gate, access, items.board_columns),
    )


def build_container(
    *,
    threads: ThreadGateway,
    settings: Settings | None = None,
    engine: AsyncEngine | None = None,
    github: GitHubClient | None = None,
    board_transport: BoardTransport | None = None,
    needs_discord: bool = False,
) -> Container:
    """Wire the application.

    `threads` is a required argument because the real gateway needs a live Discord client, which
    has to be constructed before anything that talks through it.

    `board_transport` is for the test stack, issue #271. The board reader used to be built over
    `github`, so a fake client answered its reads too; it is built over the transport now, and a
    test handing in a fake client hands in a fake transport beside it.

    `needs_discord` is for a process that only works through the queue: it takes no delivery until
    it is signed in, however long that takes. Issue #215.
    """
    settings = settings or get_settings()
    engine = engine or build_engine(
        settings.database_url.get_secret_value(), deliveries=settings.worker_concurrency
    )
    sessionmaker = build_sessionmaker(engine)

    # The App's own HTTP client, separate from the one the API client uses. It signs with a JWT
    # rather than an installation token, so sharing default headers with the client that has none
    # would be a trap waiting for somebody.
    app_http = httpx.AsyncClient(
        base_url=settings.github_api_url, timeout=settings.github_timeout_seconds
    )
    tokens = InstallationTokens(
        client_id=settings.github_app_client_id,
        private_key_pem=settings.github_app_private_key.get_secret_value(),
        http=app_http,
        directory=InstallationDirectory(sessionmaker),
    )
    if not settings.github_app_client_id or not settings.github_app_private_key.get_secret_value():
        # Said once and loudly, because the failure it causes is silent and looks like something
        # else: every request goes out unauthenticated, and every private repository then reports
        # as one that does not exist.
        logger.error(
            "no GitHub App is configured, so this bot can only read public repositories. "
            "Set SHANNON_GITHUB_APP_CLIENT_ID and SHANNON_GITHUB_APP_PRIVATE_KEY."
        )

    # One transport, shared by the API client and the board reader. Issue #271: the board reader
    # was handed the whole client for three raw reads, and the writer was a second whole client
    # built for one PATCH.
    transport = GitHubTransport(
        tokens=tokens,
        base_url=settings.github_api_url,
        timeout=settings.github_timeout_seconds,
    )
    github = github or HttpGitHubClient(transport=transport)
    # Built here rather than in `_commands`, where it used to be constructed twice, because
    # the verification service needs it too: following a one-time link is what writes a link
    # row now, so the thing that spends the link is the thing that has to be able to write one.
    # `/linked` reads it back through the same service.
    links = UserLinkingService(sessionmaker)
    # The board authorisations, and the cipher over them. Built beside the verification service
    # because following a BOARD link is what stores one, in the same way that following a LINK link
    # is what writes a `user_links` row. Issue #170.
    board_credentials = BoardCredentials(
        sessionmaker, keys=settings.board_credential_key.get_secret_value()
    )
    # A board needs no client of its own any more. Issue #170: every board call now carries the
    # authorisation of a particular person - the linker's for a read, the mover's for a write - and
    # an explicit credential wins over whatever the transport would have attached. So the boards
    # share the API's transport, and the credential that used to live in a second client built
    # around one shared token is gone with the token.
    #
    # What was here before, and why it is worth not reinventing: one classic personal access token
    # belonging to one human account, with the `project` scope across every project that account
    # could see, used by every server. A card moved from Discord appeared on GitHub as that account
    # whoever had asked, and one leak was write access to all of it.
    #
    # Half-configured deployments are told at startup, because the failure is otherwise silent and
    # looks like something else: a board that will not open reads exactly like a wrong number.
    if settings.github_board_client_id and not settings.board_credential_key.get_secret_value():
        logger.error(
            "SHANNON_GITHUB_BOARD_CLIENT_ID is set and SHANNON_BOARD_CREDENTIAL_KEY is not, so a "
            "board authorisation cannot be kept and every board will read as unauthorised. "
            "Generate a key and restart."
        )
    if settings.board_credential_key.get_secret_value() and not settings.github_board_client_id:
        logger.error(
            "SHANNON_BOARD_CREDENTIAL_KEY is set and SHANNON_GITHUB_BOARD_CLIENT_ID is not, so "
            "nobody can authorise a board at all. Register an OAuth App and restart."
        )
    # Found reviewing #201: every one-time link now goes through Discord before GitHub, so a
    # deployment that set up a GitHub sign-in and not the Discord half refuses every link. That is
    # the decision - failing closed - and it is said once here rather than discovered command by
    # command. With the redirect it needs, which is the step most likely to be missed.
    wants_a_sign_in = bool(
        settings.github_app_client_secret.get_secret_value() or settings.github_board_client_id
    )
    if wants_a_sign_in and not (
        settings.discord_client_id and settings.discord_client_secret.get_secret_value()
    ):
        logger.error(
            "SHANNON_DISCORD_CLIENT_ID and SHANNON_DISCORD_CLIENT_SECRET are not both set, so "
            "every one-time link is refused: /link, /register, /unregister, /board link and "
            "/board authorise. On the bot's Discord application, add the OAuth2 redirect "
            "%s/oauth/discord/callback, set both and restart.",
            settings.public_base_url.rstrip("/") or "<SHANNON_PUBLIC_BASE_URL>",
        )

    # One reader for both callers. Two would each pay the owner-kind lookup and each keep
    # their own field cache, and the command would be warming a cache the poller never sees.
    #
    # SHANNON_BOARD_MAY_MOVE_CARDS is applied HERE, to the writer, and not by withholding the
    # whole object from the workflow. Both gates then mean one thing - no writer, no write -
    # and `move_card` already answers NO_WRITER for it. Withholding the object also withheld
    # `order_for`, so a deployment that merely did not want the bot writing to its board
    # silently lost the rule that refuses a move the board's column order forbids. That is
    # issue #179: one flag, two failures, and only one of them was the flag's business.
    # The write half, and it carries NO credential of its own. Every board write now passes an
    # explicit authorisation - the member who asked for it - and an explicit credential wins over
    # whatever the transport would otherwise attach. With no tokens here, a write with nobody behind
    # it goes out anonymous and GitHub answers 401: the new rule is a fact of the wiring rather than
    # a check somebody could forget. Issue #271: the same connection as the reads rather than a
    # second whole client built for one PATCH, so there is nothing more to close.
    #
    # Not the App client, because `GitHubClient` deliberately does not carry `patch_json` - see
    # `WritesJson` - and putting it there would hand every service in this project the ability to
    # write to any path with an installation token.
    board_writer = board_transport or transport.without_tokens()

    boards = HttpProjectBoards(
        board_transport or transport,
        # Whose authorisation each board's own reads are made under. Issue #170: resolved per
        # board rather than per owner, because two servers may link two different boards owned by
        # the same account and an owner-keyed lookup would cross between them.
        board_credentials,
        writer=board_writer if settings.board_may_move_cards else None,
    )

    # One linking service for the command and for the OAuth callback. Issue #201: following a board
    # link is what links the board now, in the same way that following a LINK link is what writes a
    # `user_links` row - so the service that spends the link needs it, and it is built first. One
    # instance rather than two, so the picker's memory is the one the command sees.
    board_linking = BoardLinkingService(
        sessionmaker, boards, OwnerBoards(boards, board_credentials), board_credentials
    )
    # One gate for every command and for the board link's second check. Found reviewing #201: a
    # board link asks Discord again, when it is followed, for the tier the command was gated on,
    # and it has to read that tier exactly as the command did.
    #
    # Issue #94: where the deployment asks for it, the gate is handed GitHub as a second way in,
    # so every command and the board link's check get it at once. Off, it is handed nothing, and
    # every gate is the role check alone with no read behind it.
    gate = PermissionGate(
        ConfiguredRoles.from_settings(settings),
        GitHubTierGrants(sessionmaker, github) if settings.github_access_grants_tiers else None,
    )
    verification = GitHubIdentityVerification(
        sessionmaker,
        links,
        board_credentials,
        board_links=board_linking,
        tiers=MemberTiers(threads, gate),
        # The GitHub App, for `/link`, `/register` and `/unregister`. It asks GitHub for no scope,
        # so `scope` keeps its empty default.
        identity=OAuthClient(
            client_id=settings.github_app_client_id,
            client_secret=settings.github_app_client_secret.get_secret_value(),
        ),
        oauth_url=settings.github_oauth_url,
        public_base_url=settings.public_base_url,
        http=app_http,
        api_url=settings.github_api_url,
        # The second GitHub application, and the only one of the two that asks GitHub for a scope
        # (the Discord application below asks Discord for `identify`). A deployment that has
        # registered no OAuth App gets `NO_APPLICATION` here, which makes `can_authorise_a_board`
        # false and the command refuse - rather than a link to an application that does not exist.
        board=OAuthClient(
            client_id=settings.github_board_client_id,
            client_secret=settings.github_board_client_secret.get_secret_value(),
            scope=BOARD_SCOPE,
        ),
        # The bot's own Discord application, which every link now goes through before GitHub so
        # that only the member it was issued for can follow it. Found reviewing #201. Unset leaves
        # this unconfigured, and every command that hands out a link refuses.
        discord=OAuthClient(
            client_id=settings.discord_client_id,
            client_secret=settings.discord_client_secret.get_secret_value(),
            scope=DISCORD_SCOPE,
        ),
    )
    # Issue #94. GitHub only stands in for the account a member proved through a link, so a
    # deployment that cannot hand one out has turned the setting on for nobody who had not proved
    # one already. Said once here, like the Discord half above, rather than found out by every
    # member it refuses.
    if settings.github_access_grants_tiers and not verification.can_prove_identity:
        logger.error(
            "SHANNON_GITHUB_ACCESS_GRANTS_TIERS is on, but /link cannot prove an account here, so "
            "GitHub access lets in nobody who has not proved one already. Set "
            "SHANNON_GITHUB_APP_CLIENT_ID, SHANNON_GITHUB_APP_CLIENT_SECRET, "
            "SHANNON_PUBLIC_BASE_URL, SHANNON_DISCORD_CLIENT_ID and SHANNON_DISCORD_CLIENT_SECRET, "
            "and restart."
        )

    pr_sync, issue_sync = _sync_services(sessionmaker, threads)
    queue = WebhookDeliveryQueue(sessionmaker)
    event_router = _event_router(
        sessionmaker,
        threads,
        github,
        pr_sync,
        issue_sync,
        # Half of what a delivery is given, so slow reads leave the claim and the post their room,
        # and lowering the deadline cannot leave the reads outlasting it. That is a reply's
        # thread, and since issue #263 a review asking for changes too: its commits, those of
        # each merged layer below it (#349), its inline comments and each file's history, one
        # after another inside the same half. Since issue #348 it is also what happened to a pull
        # request, for a dismissed review.
        thread_read_within=timedelta(seconds=settings.worker_delivery_timeout_seconds / 2),
        delivery_within=timedelta(seconds=settings.worker_delivery_timeout_seconds),
        # The stack line's redraws, fitted to a slice of one delivery's budget.
        regenerate=_stack_redraws(sessionmaker, github, threads),
    )
    # Built here rather than inside `_commands`, because three things hold it: the two commands,
    # the gateway listener that fills it with what people say, and the process that has to load
    # its set before the gateway connects.
    conversations = ConversationLog(sessionmaker, threads)

    # One for the picker and the workflow both, so the columns a person was just offered are the
    # ones their status label is spelled and coloured from, out of the same cached answer.
    board_columns = BoardColumns(sessionmaker, boards)

    # After the board reader, because the workflow is handed it: a status set in Discord drags
    # the card to match, and the board's own column order decides whether the move is allowed
    # at all. Handed over unconditionally - what a deployment can turn off is the WRITE, which
    # is gated on the writer above. Reading a board to refuse an illegal move costs a read this
    # bot already makes, and a server with a linked board asked for those columns to mean
    # something.
    workflow = build_item_workflow(
        sessionmaker,
        github,
        threads,
        pr_sync=pr_sync,
        issue_sync=issue_sync,
        # Turns the member who ran /status or /priority into the credential their card move goes
        # out under, so GitHub's board history names them rather than one shared account.
        authorisations=board_credentials,
        cards=boards,
        # Issue #246: a status label is `status: ` and the board's own column, in its colour.
        columns=board_columns,
    )

    # One for the worker and the flusher both: a transcript GitHub cannot take while it is down is
    # held for as long as a delivery is (#324), so raising SHANNON_WORKER_MAX_ATTEMPTS through an
    # outage stretches the two together.
    worker_settings = WorkerSettings.from_settings(settings)
    if needs_discord:
        worker_settings = replace(worker_settings, gateway_wait=None)
    workers = [
        DeliveryWorker(queue, event_router, worker_settings, verification, sweeps=number == 0)
        for number in range(settings.worker_concurrency)
    ]

    # Opens nothing until the poller asks for the lead, so a process that may not poll never does.
    poll_lead = PollLead(engine)

    return Container(
        settings=settings,
        engine=engine,
        sessionmaker=sessionmaker,
        github=github,
        queue=queue,
        worker=workers[0],
        workers=DeliveryWorkers(
            workers,
            gateway_wait=worker_settings.gateway_wait,
            # There is one main process and any number of these, and in a container the host name
            # is the id `docker ps` lists.
            process=f"worker@{gethostname()}" if needs_discord else "main",
        ),
        poller=ProjectPoller(
            sessionmaker,
            boards,
            build_item_sync(sessionmaker, threads, TicketPolicy()),
            workflow,
            threads,
            poll_lead,
            polling=settings.poll_boards,
            interval=settings.project_poll_seconds,
            may_set_status=settings.board_may_set_status,
        ),
        event_router=event_router,
        pr_sync=pr_sync,
        issue_sync=issue_sync,
        verification=verification,
        conversations=conversations,
        flusher=TranscriptFlusher(
            sessionmaker,
            TranscriptPublisher(github),
            threads,
            quiet_gap=timedelta(seconds=settings.conversation_quiet_seconds),
            tick=timedelta(seconds=settings.conversation_flush_tick_seconds),
            held_through_outage=worker_settings.total_backoff(),
        ),
        # Through the gateway the bot holds, which shuts an item's thread again after a reminder
        # goes off in one that had been shut.
        reminders=ReminderSender(
            sessionmaker,
            threads,
            KeepsThreadsShut(sessionmaker, threads),
            tick=timedelta(seconds=settings.reminder_tick_seconds),
        ),
        commands=_commands(
            _Shared(
                sessionmaker=sessionmaker,
                github=github,
                gate=gate,
                access=GitHubAccess(
                    sessionmaker, github, verification, settings.require_proved_links
                ),
            ),
            _ItemPaths(
                workflow=workflow,
                pr_sync=pr_sync,
                issue_sync=issue_sync,
                refresh=_refresh(sessionmaker, github, threads, boards),
                regenerate=_regenerate(sessionmaker, github, threads),
                relocation=_relocation(sessionmaker, github, threads),
                people=_people(
                    sessionmaker,
                    github,
                    verification,
                    require_proved=settings.require_proved_links,
                ),
                board_columns=board_columns,
            ),
            _Identities(
                installations=tokens,
                verification=verification,
                links=links,
                boards=board_linking,
                board_credentials=board_credentials,
            ),
            conversations,
            capturing=settings.capture_discord_messages,
        ),
        also_opened=(app_http, transport, poll_lead),
    )
