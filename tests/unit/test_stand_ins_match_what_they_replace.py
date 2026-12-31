"""Every fake must offer everything the protocol it stands in for offers.

Protocols are structural, and the type checkers compare a fake against one only where a checked
file hands it over as that protocol, so a fake that drifts narrower than the real thing can fail
nothing. It removes a path from what the suite can reach, and the suite keeps reporting green
over the hole.

Signatures are compared as well as names: a fake taking `thread` where the real one takes
`thread_id` will accept a call production would reject.
"""

from __future__ import annotations

import inspect
from typing import Any

import discord
import pytest

# `typing` has this from 3.13 on, and 3.12 is still supported. Before it, the only way in was
# `__protocol_attrs__`, which no stub declares, so neither checker could follow it.
from typing_extensions import get_protocol_members

from shannon.api.dependencies import EventIntake
from shannon.api.routes.health import Liveness
from shannon.api.routes.oauth import RunsTheRoundTrip
from shannon.commands._guards import DecidesGitHubAccess
from shannon.commands.board import AuthorisesBoards, ForgetsAuthorisations, LinksBoards
from shannon.commands.conversations import LogsConversations
from shannon.commands.labels import SetsLabels, SuggestsLabels
from shannon.commands.link import ProvesIdentity
from shannon.commands.link_team import LinksTeams
from shannon.commands.linked import OffersLinks, RemembersWhoIsLinked
from shannon.commands.mentions import RemembersWhoWantsPinging
from shannon.commands.people import PutsSomebodyOnAnItem
from shannon.commands.refresh import RefreshesARepository
from shannon.commands.regenerate import RedrawsAnItem
from shannon.commands.register import RegistersRepositories
from shannon.commands.register import VerifiesIdentity as ProvesBeforeRegistering
from shannon.commands.remind import SetsReminders
from shannon.commands.set_channel import MapsChannels, RelocatesThreads
from shannon.commands.sync_link import SyncsByLink
from shannon.commands.track import ChoosesWhatAThreadIsTold
from shannon.commands.unregister import UnregistersRepositories, VerifiesIdentity
from shannon.commands.workflow import MovesItems, OffersColumns
from shannon.container import BoardTransport, Container
from shannon.db.poll_lead import PollLead
from shannon.db.stores.muted_members import MutedMemberStore
from shannon.db.stores.team_links import TeamLinkStore
from shannon.db.stores.user_links import UserLinkStore
from shannon.discord_bot.capture import NamesRolesAndChannels, Said
from shannon.discord_bot.client import CapturesMessages, ShannonBot
from shannon.discord_bot.invocation import (
    Caller,
    DiscordInvocation,
    FollowsUp,
    Invocation,
    Responds,
    SentReply,
)
from shannon.discord_bot.permissions import GrantsTiers, MemberTiers, RoleNames
from shannon.discord_bot.rest_client import RestThreadGateway, SignedInClient
from shannon.discord_bot.roles import ConfiguredRoles
from shannon.discord_bot.threads import (
    ArchivesThreads,
    DiscordThreadGateway,
    FindsMembers,
    FindsThreads,
    OpensThreads,
    PostsInChannels,
    PostsToThread,
    ShutsThread,
    ThreadGateway,
)
from shannon.domain.models import ItemNote
from shannon.github.client import (
    GitHubClient,
    HttpGitHubClient,
    ListsOpenItems,
    LooksUpUsers,
    ReadsCommits,
    ReadsDismissals,
    ReadsFileHistory,
    ReadsReviewComments,
    ReadsStacks,
    ReadsWhoWroteIt,
)
from shannon.github.installations import InstallationTokens, ResolvesInstallations
from shannon.github.projects import (
    HttpProjectBoards,
    ReadsJson,
    WhoTheBoardIsReadAs,
    WritesJson,
)
from shannon.github.transport import GitHubTransport, SuppliesTokens
from shannon.github.webhooks.events import EventHandler
from shannon.github.webhooks.router import EventRouter
from shannon.runtime.lifespan import (
    FlushesTranscripts,
    Gateway,
    PollsABoard,
    ProcessParts,
    ReloadsConversations,
    RunsDeliveries,
    SendsReminders,
)
from shannon.runtime.liveness import ProcessLiveness
from shannon.runtime.worker_lifespan import WorkerParts
from shannon.services.access import GitHubAccess
from shannon.services.access import ProvesAccounts as AccessProvesAccounts
from shannon.services.access import ReadsPermissions as AccessReadsPermissions
from shannon.services.board_credentials import BoardCredentials, Granted
from shannon.services.boards import (
    BoardColumns,
    BoardLinkingService,
    HeldAuthorisation,
    HoldsBoardAuthorisations,
    ReadsColumns,
    ReadsProjects,
)
from shannon.services.card_fates import ReadsOneCard
from shannon.services.channels import ChannelMappingService
from shannon.services.checks import Announces, CheckSuiteAnnouncer, ReadsChecksAndItems
from shannon.services.delivery.queue import (
    DeliveryInbox,
    DeliveryQueue,
    WebhookDeliveryQueue,
)
from shannon.services.delivery.side_by_side import DeliveryWorkers
from shannon.services.delivery.worker import DeliveryWorker, Dispatch, SpentLinks
from shannon.services.installations import InstallationDirectory
from shannon.services.label_definitions import DefinesLabels, LabelDefinitions
from shannon.services.labels import ListsLabels
from shannon.services.landed import KnowsWhatLanded, LandedBelow
from shannon.services.leading import HoldsTheLead
from shannon.services.linking import KnowsAccountKinds, TeamLinkingService, UserLinkingService
from shannon.services.mentions import MentionPreferences
from shannon.services.notes import ItemNoteMirror, MirrorsNotes
from shannon.services.people import ItemPeople, PutsPeopleOnItems
from shannon.services.people import ProvesAccounts as PeopleProvesAccounts
from shannon.services.projects import (
    MovesStatus,
    ProjectPoller,
    ReadsBoardsAndCards,
)
from shannon.services.registration import (
    FindsInstallations,
    ReadsRepositories,
    RepositoryRegistrationService,
)
from shannon.services.reminders.book import ReminderBook
from shannon.services.reminders.send import ReminderSender, ShutsWhereItPosted
from shannon.services.reviews import EveryoneApprovedLine, ReadsAPullRequestAndItsReviews
from shannon.services.sync.announcements import AnnouncesInThread, PostsAndKnowsItsServers
from shannon.services.sync.commit_lines import CommitLine
from shannon.services.sync.draft_cards import ReadsBoards
from shannon.services.sync.draft_lines import DraftSwitchLine
from shannon.services.sync.items import (
    ItemSyncService,
    Notifier,
    OpensAndShutsThreads,
    RecordsItems,
    SyncsItems,
    ThreadBinding,
)
from shannon.services.sync.label_lines import LabelLine
from shannon.services.sync.manual import ManualSync
from shannon.services.sync.notifications import (
    ActorNotifier,
    FindsMutedMembers,
    ResolvesMentions,
)
from shannon.services.sync.policies import (
    IssuePolicy,
    PullRequestPolicy,
    SyncPolicy,
    TicketPolicy,
)
from shannon.services.sync.recording import ItemRecorder
from shannon.services.sync.refresh import RepositoryRefresh
from shannon.services.sync.regenerate import ItemRegeneration
from shannon.services.sync.relocation import MovesThreadsBetweenChannels, ThreadRelocation
from shannon.services.sync.shutting import KeepsThreadsShut
from shannon.services.sync.stacks import ReadsStacksAndLayers
from shannon.services.sync.state_lines import StateLine
from shannon.services.sync.threads import ItemThreads
from shannon.services.tier_grants import GitHubTierGrants, ReadsStanding
from shannon.services.tracking import ThreadTracking
from shannon.services.transcripts.flush import TranscriptFlusher
from shannon.services.transcripts.lines import HasABody
from shannon.services.transcripts.log import ConversationLog
from shannon.services.transcripts.publish import SaysThings
from shannon.services.unregistration import (
    ReadsPermissions,
    RepositoryUnregistrationService,
)
from shannon.services.verification import (
    BindsProvedAccounts,
    GitHubIdentityVerification,
    HoldsTiers,
    KeepsBoardAuthorisations,
    LinksTheBoardChosen,
)
from shannon.services.workflow import (
    EnsuresLabels,
    ItemWorkflow,
    LabelsItems,
    MovesCards,
    NamesColumns,
    WhoIsMovingTheCard,
)
from tests.fakes.board_credentials import FakeBoardCredentials
from tests.fakes.board_links import NoBoardLinks
from tests.fakes.boards import FakeBoard
from tests.fakes.discord_objects import (
    FakeFollowup,
    FakeGuild,
    FakeInteraction,
    FakeMember,
    FakeMessage,
    FakeResponse,
    FakeWebhookMessage,
)
from tests.fakes.github import FakeGitHubClient, FakeGitHubTransport
from tests.fakes.grants import FakeGrants
from tests.fakes.handlers import RecordingHandler
from tests.fakes.landed import FakeLanded
from tests.fakes.lead import FakeLead
from tests.fakes.liveness import FakeLiveness
from tests.fakes.queues import InMemoryDeliveryQueue
from tests.fakes.threads import FakeThreadGateway
from tests.fakes.tiers import FakeTiers
from tests.fakes.verification import FakeVerification
from tests.unit.commands.conftest import FakeAccess

# Both halves matter. The fakes are what the tests run against, and the real implementations are
# what production runs against, and a type checker compares either against a protocol only where
# something hands it over as one.
IMPLEMENTATIONS: list[tuple[type[Any], type[Any]]] = [
    (ThreadGateway, FakeThreadGateway),
    (ThreadGateway, DiscordThreadGateway),
    (OpensThreads, DiscordThreadGateway),
    (PostsToThread, DiscordThreadGateway),
    (PostsInChannels, DiscordThreadGateway),
    (PostsInChannels, FakeThreadGateway),
    (ShutsThread, DiscordThreadGateway),
    # Issue #185.
    (ArchivesThreads, DiscordThreadGateway),
    (ArchivesThreads, FakeThreadGateway),
    (FindsThreads, DiscordThreadGateway),
    (FindsThreads, FakeThreadGateway),
    (MovesThreadsBetweenChannels, DiscordThreadGateway),
    (MovesThreadsBetweenChannels, FakeThreadGateway),
    (RelocatesThreads, ThreadRelocation),
    (OpensAndShutsThreads, DiscordThreadGateway),
    # Issue #273. A claimed line asks whether a refusal meant the bot was out of the server, so
    # both sides are rows: every check and round-up test posts through the fake.
    (PostsAndKnowsItsServers, DiscordThreadGateway),
    (PostsAndKnowsItsServers, FakeThreadGateway),
    (GitHubClient, FakeGitHubClient),
    (GitHubClient, HttpGitHubClient),
    (LooksUpUsers, FakeGitHubClient),
    (LooksUpUsers, HttpGitHubClient),
    (ListsOpenItems, FakeGitHubClient),
    (ListsOpenItems, HttpGitHubClient),
    (ReadsCommits, FakeGitHubClient),
    (ReadsCommits, HttpGitHubClient),
    # Issue #271: `ReadsChecks` and `ReadsReviews` are gone, never consumed. These are the roles
    # their consumers declare instead, against both clients the check announcer and the approval
    # round-up are handed.
    (ReadsChecksAndItems, FakeGitHubClient),
    (ReadsChecksAndItems, HttpGitHubClient),
    (ReadsAPullRequestAndItsReviews, FakeGitHubClient),
    (ReadsAPullRequestAndItsReviews, HttpGitHubClient),
    (ReadsWhoWroteIt, FakeGitHubClient),
    (ReadsWhoWroteIt, HttpGitHubClient),
    (ReadsReviewComments, FakeGitHubClient),
    (ReadsReviewComments, HttpGitHubClient),
    (KnowsWhatLanded, FakeLanded),
    (KnowsWhatLanded, LandedBelow),
    (ReadsDismissals, FakeGitHubClient),
    (ReadsDismissals, HttpGitHubClient),
    (ReadsFileHistory, FakeGitHubClient),
    (ReadsFileHistory, HttpGitHubClient),
    (ReadsStacks, FakeGitHubClient),
    (ReadsStacks, HttpGitHubClient),
    (ReadsStacksAndLayers, FakeGitHubClient),
    (ReadsStacksAndLayers, HttpGitHubClient),
    # `ReadsJson` was missing from this table all along, and `get_json` and `get_pages` have just
    # grown a parameter in three places at once. This is exactly the drift the file exists for.
    # Since issue #271 it is the transport that the board reader is built over, and its write half
    # with it; the fake is what the container under test is handed instead.
    (ReadsJson, GitHubTransport),
    (ReadsJson, FakeGitHubTransport),
    (WritesJson, GitHubTransport),
    (WritesJson, FakeGitHubTransport),
    (BoardTransport, GitHubTransport),
    (BoardTransport, FakeGitHubTransport),
    (SuppliesTokens, InstallationTokens),
    (ResolvesInstallations, InstallationDirectory),
    (ReadsPermissions, FakeGitHubClient),
    (ReadsPermissions, HttpGitHubClient),
    (FindsInstallations, InstallationTokens),
    (VerifiesIdentity, GitHubIdentityVerification),
    (UnregistersRepositories, RepositoryUnregistrationService),
    (RedrawsAnItem, ItemRegeneration),
    # The second thing in this project that writes to GitHub, and the first that writes a
    # person. Both sides, because the fake is what every test of it runs against.
    (PutsPeopleOnItems, HttpGitHubClient),
    (PutsPeopleOnItems, FakeGitHubClient),
    (PutsSomebodyOnAnItem, ItemPeople),
    (DeliveryInbox, InMemoryDeliveryQueue),
    (DeliveryInbox, WebhookDeliveryQueue),
    (DeliveryQueue, WebhookDeliveryQueue),
    (SyncPolicy, PullRequestPolicy),
    (SyncPolicy, IssuePolicy),
    (SyncPolicy, TicketPolicy),
    (Liveness, ProcessLiveness),
    (Notifier, ActorNotifier),
    (ThreadBinding, ItemThreads),
    (SyncsItems, ItemSyncService),
    (RecordsItems, ItemRecorder),
    (EventIntake, EventRouter),
    (Gateway, ShannonBot),
    # Issue #215. The worker process's side of Discord, behind the same two roles.
    (Gateway, SignedInClient),
    (ThreadGateway, RestThreadGateway),
    (ProcessParts, Container),
    (WorkerParts, Container),
    (RunsDeliveries, DeliveryWorker),
    # Issue #215. What the process runs now: every worker it has, behind the same two calls.
    (RunsDeliveries, DeliveryWorkers),
    # Missing until #272: the one role the lifespan declares that had no row.
    (PollsABoard, ProjectPoller),
    # Issue #214. The database side is the lock itself, so both have to answer the poller alike.
    (HoldsTheLead, PollLead),
    (HoldsTheLead, FakeLead),
    # Issue #103. One object behind four protocols, which is the point of splitting them: the
    # gateway listener can capture a message and cannot start or stop logging, and the process
    # can fill the set and cannot do either.
    (LogsConversations, ConversationLog),
    (CapturesMessages, ConversationLog),
    (ReloadsConversations, ConversationLog),
    (FlushesTranscripts, TranscriptFlusher),
    (SaysThings, FakeGitHubClient),
    (SaysThings, HttpGitHubClient),
    (BindsProvedAccounts, UserLinkingService),
    # Missing until issue #201 gave it a second member. `usable` is read before anybody is sent to
    # GitHub, and an implementation without it would fail only once somebody tried.
    (KeepsBoardAuthorisations, BoardCredentials),
    (ProvesIdentity, GitHubIdentityVerification),
    # Missing until #201's review renamed what each of them reads. Three protocols over one
    # service, each declared where it is consumed, so each is a separate place to drift.
    (ProvesBeforeRegistering, GitHubIdentityVerification),
    (AuthorisesBoards, GitHubIdentityVerification),
    # Found reviewing #201: a board link asks Discord again, when it is followed, whether the
    # member still holds the tier. Both sides of each, because every test that follows a board
    # link runs against the fakes.
    (HoldsTiers, MemberTiers),
    (HoldsTiers, FakeTiers),
    (FindsMembers, DiscordThreadGateway),
    (FindsMembers, FakeThreadGateway),
    (LinksTeams, TeamLinkingService),
    (ResolvesMentions, UserLinkStore),
    (ResolvesMentions, TeamLinkStore),
    (FindsMutedMembers, MutedMemberStore),
    (RemembersWhoWantsPinging, MentionPreferences),
    (RegistersRepositories, RepositoryRegistrationService),
    (MapsChannels, ChannelMappingService),
    (SyncsByLink, ManualSync),
    (MovesItems, ItemWorkflow),
    (LabelsItems, HttpGitHubClient),
    (LabelsItems, FakeGitHubClient),
    (ReadsBoards, HttpProjectBoards),
    # The fake side, which `ReadsBoards` had no row for. Two things mirror a draft card now,
    # so a fake that drifts narrower than the protocol would be found by whichever caller
    # happened to use the missing method rather than here.
    (ReadsBoards, FakeBoard),
    # Issue #198. The poller asks more than `/refresh` does - a card the listing left out, read on
    # its own, and what another read of a board would cost - and its fake has to answer both.
    (ReadsBoardsAndCards, HttpProjectBoards),
    (ReadsBoardsAndCards, FakeBoard),
    # Missing until #271: the three other protocols the board client is wired behind. Real side
    # only, because their stand-ins live in the test modules that use them, where pyright already
    # checks them at the point they are handed over.
    (MovesCards, HttpProjectBoards),
    (ReadsProjects, HttpProjectBoards),
    (ReadsColumns, HttpProjectBoards),
    (RoleNames, ConfiguredRoles),
    (MirrorsNotes, ItemNoteMirror),
    (Liveness, FakeLiveness),
    (EventHandler, RecordingHandler),
    # Every announcer on one seam. None has a stand in, because a test that wants to know
    # what reached a thread reads the fake gateway's posts instead, so these are the
    # real-only shape `(Notifier, ActorNotifier)` already has.
    (AnnouncesInThread, LabelLine),
    (AnnouncesInThread, StateLine),
    (AnnouncesInThread, DraftSwitchLine),
    # Issue #229. A reminder knows only the channel it went off in, which may be an item's thread.
    (ShutsWhereItPosted, KeepsThreadsShut),
    (SetsReminders, ReminderBook),
    (SendsReminders, ReminderSender),
    # Issue #163.
    (ChoosesWhatAThreadIsTold, ThreadTracking),
    # Issue #232. The service that binds a link reads it back, so one class answers two protocols,
    # and the one that hands links out says whether it can.
    (RemembersWhoIsLinked, UserLinkingService),
    (OffersLinks, GitHubIdentityVerification),
    # Issue #94. GitHub standing in for a role: the gate asks whatever it was handed, and every
    # guard test hands it the fake. The service asks GitHub one question, and both clients have
    # to answer it with the account id, which is what the grant compares.
    (GrantsTiers, GitHubTierGrants),
    (GrantsTiers, FakeGrants),
    (ReadsStanding, HttpGitHubClient),
    (ReadsStanding, FakeGitHubClient),
    # Missing until #243's review: two stand-ins in tests/fakes that nothing here checked. The two
    # board questions from #170 and the one-click link from #201, both halves of each.
    (WhoTheBoardIsReadAs, BoardCredentials),
    (WhoTheBoardIsReadAs, FakeBoardCredentials),
    (WhoIsMovingTheCard, BoardCredentials),
    (WhoIsMovingTheCard, FakeBoardCredentials),
    (LinksTheBoardChosen, BoardLinkingService),
    (LinksTheBoardChosen, NoBoardLinks),
    # Issue #266. The OAuth routes' slice of the verification service, declared where the routes
    # use it, and the stand-in their tests run against.
    (RunsTheRoundTrip, GitHubIdentityVerification),
    (RunsTheRoundTrip, FakeVerification),
    # Missing until #267: the last protocols declared in shannon/commands with no row, each against
    # the class `container._commands` hands it. `ItemWorkflow` twice, because the label picker
    # holds it behind the handle that can only suggest.
    (LinksBoards, BoardLinkingService),
    (ForgetsAuthorisations, BoardCredentials),
    (OffersColumns, BoardColumns),
    (RefreshesARepository, RepositoryRefresh),
    (SetsLabels, ItemWorkflow),
    (SuggestsLabels, ItemWorkflow),
    (DecidesGitHubAccess, GitHubAccess),
    # Four commands ask GitHub through it, and every test of them asks this stand-in instead. It
    # lives in the commands' conftest rather than tests/fakes, since nothing outside them uses it.
    (DecidesGitHubAccess, FakeAccess),
    # Missing until #273: every role shannon/services declares, against what the container hands
    # it, and its stand-in in tests/fakes where there is one. Three names are declared twice, so
    # those come in under the consumer's name.
    # Composites with nothing of their own have no row: the rows of their parts check them.
    # Renders, RendersApproval and both Renderer have none either: functions fill them.
    (AccessReadsPermissions, HttpGitHubClient),
    (AccessReadsPermissions, FakeGitHubClient),
    (AccessProvesAccounts, GitHubIdentityVerification),
    (PeopleProvesAccounts, GitHubIdentityVerification),
    (HoldsBoardAuthorisations, BoardCredentials),
    (HeldAuthorisation, Granted),
    (HasABody, ItemNote),
    (Announces, CheckSuiteAnnouncer),
    (Dispatch, EventRouter),
    (SpentLinks, GitHubIdentityVerification),
    (DefinesLabels, HttpGitHubClient),
    (DefinesLabels, FakeGitHubClient),
    (ListsLabels, HttpGitHubClient),
    (ListsLabels, FakeGitHubClient),
    (KnowsAccountKinds, HttpGitHubClient),
    (KnowsAccountKinds, FakeGitHubClient),
    (MovesStatus, ItemWorkflow),
    (ReadsOneCard, HttpProjectBoards),
    (ReadsOneCard, FakeBoard),
    (ReadsRepositories, HttpGitHubClient),
    (ReadsRepositories, FakeGitHubClient),
    (EnsuresLabels, LabelDefinitions),
    (NamesColumns, BoardColumns),
    (AnnouncesInThread, EveryoneApprovedLine),
    (AnnouncesInThread, CommitLine),
    # Issue #207. What every command reads its interaction through, against the adapter over the
    # real one and the stand-in every command test runs against. The parts are rows of their own,
    # against discord.py's classes as well as the fakes: the adapter's properties hand those over,
    # so a member discord.py renames fails here, naming it, as well as in the type checkers.
    (Invocation, DiscordInvocation),
    (Invocation, FakeInteraction),
    (Responds, discord.InteractionResponse),
    (Responds, FakeResponse),
    (FollowsUp, discord.Webhook),
    (FollowsUp, FakeFollowup),
    (SentReply, discord.WebhookMessage),
    (SentReply, FakeWebhookMessage),
    (Caller, FakeMember),
    # Issue #207. What capture reads off a message, against discord.py's own and the stand-in
    # every capture test runs against. The guild's two lookups are a row of their own, since
    # they are the part with signatures to drift.
    (Said, discord.Message),
    (Said, FakeMessage),
    (NamesRolesAndChannels, discord.Guild),
    (NamesRolesAndChannels, FakeGuild),
]


def parameters_of(member: Any) -> inspect.Signature | None:
    """The signature, or None for anything that is not a plain function.

    Properties and attributes have nothing to compare, and asking for a signature raises rather
    than returning something empty, so they are checked for presence only.
    """
    if not inspect.isfunction(member):
        return None
    return inspect.signature(member)


def accepts_everything_promised(promised: inspect.Signature, real: inspect.Signature) -> str | None:
    """Whether a call written against `promised` is one `real` will accept.

    Not equality. An implementation may take more than the protocol declares as long as the
    extra arguments have defaults, which is how `discord.Client.start(token, *, reconnect=True)`
    satisfies a protocol that only ever passes a token. What it may not do is rename a parameter
    the protocol names, or require one the protocol does not know to pass.
    """
    wanted = [n for n in promised.parameters if n != "self"]
    have = {n: p for n, p in real.parameters.items() if n != "self"}

    missing = [n for n in wanted if n not in have]
    if missing:
        return f"does not accept {missing}"

    required = [
        n
        for n, p in have.items()
        if n not in wanted
        and p.default is inspect.Parameter.empty
        and p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]
    if required:
        return f"demands {required}, which no caller of the protocol knows to pass"
    return None


def offers(implementation: type[Any], name: str) -> bool:
    """Whether the class has the member, or declares it for every instance to have.

    An attribute set in `__init__` is not on the class until an instance exists, and building one
    of every implementation here would need everything each is built from. So an annotation on
    the class counts, which is how a dataclass field with a factory and a stand-in's declared
    attributes are found (#207). Only an annotation: a name merely mentioned in a docstring or a
    method body is not one.
    """
    return hasattr(implementation, name) or any(
        name in inspect.get_annotations(klass) for klass in implementation.__mro__
    )


def describe(protocol: type[Any], implementation: type[Any]) -> str:
    return f"{implementation.__name__} against {protocol.__name__}"


@pytest.mark.parametrize(
    ("protocol", "implementation"), IMPLEMENTATIONS, ids=lambda value: value.__name__
)
class TestNothingIsNarrowerThanWhatItReplaces:
    def test_every_member_exists(self, protocol: type[object], implementation: type[Any]) -> None:
        missing = sorted(
            name for name in get_protocol_members(protocol) if not offers(implementation, name)
        )

        assert not missing, (
            f"{describe(protocol, implementation)} is missing {missing}. Anything reaching for "
            f"those goes untested rather than failing."
        )

    def test_every_member_takes_the_same_arguments(
        self, protocol: type[object], implementation: type[Any]
    ) -> None:
        differences = []
        for name in sorted(get_protocol_members(protocol)):
            promised = parameters_of(getattr(protocol, name, None))
            real = parameters_of(getattr(implementation, name, None))
            # None on either side means there is nothing to compare: a property, an attribute, or
            # a member the presence test above already reports on.
            if promised is None or real is None:
                continue
            complaint = accepts_everything_promised(promised, real)
            if complaint:
                differences.append(f"{name}: {complaint}")

        assert not differences, f"{describe(protocol, implementation)} differs: {differences}"
