from __future__ import annotations

from dataclasses import dataclass, field

from shannon.discord_bot.errors import (
    DiscordGatewayError,
    DiscordPermissionError,
    ThreadNotFoundError,
    ThreadStartedEmptyError,
)
from shannon.discord_bot.layout import as_message
from shannon.discord_bot.panels import PANEL_BUDGET, Panel
from shannon.discord_bot.safe_text import MESSAGE_LIMIT
from shannon.discord_bot.threads import Notify, ThreadHandle, truncate_thread_name
from tests.support.views import parts_in, words


@dataclass
class FakeThread:
    thread_id: int
    channel_id: int
    name: str
    messages: dict[int, str] = field(default_factory=dict)
    metadata_message_id: int | None = None
    locked: bool = False
    archived: bool = False


class FakeThreadGateway:
    """ThreadGateway backed by dictionaries.

    Records enough to assert that a second webhook edited the existing thread instead of
    opening a new one.
    """

    def __init__(self) -> None:
        self.threads: dict[int, FakeThread] = {}
        self.created: list[FakeThread] = []
        self.posts: list[tuple[int, str]] = []
        # Every panel handed to this gateway, for a test that wants the structure rather than
        # the words: the colour of a card, whether it carries a picture, what the blocks are.
        self.panels: list[Panel] = []
        # What each write said it was allowed to notify, beside what it wrote. Kept apart from
        # `posts` above, which around fifty tests read as (thread, content) and which is not worth
        # churning for this.
        #
        # None and () are different answers and the distinction is the point: None is a caller
        # with no opinion, leaving the client's own rule in force, and () is a caller saying
        # nobody. A test that asserts on one and means the other proves nothing.
        self.allowed: list[tuple[str, int, str, Notify]] = []
        # Every rewrite of an existing thread, whether or not anything about it changed. A rename
        # only records a new name, so it cannot show a thread being written twice with the same
        # content, which is what a card mirrored twice looks like.
        self.updates: list[int] = []
        # Issue #165. Every rewrite of ONE message that landed, as (thread, message, content).
        # Separate from `updates` above, which is the metadata block's whole-thread rewrite and
        # renames the thread in the same call; these two are different operations and a test that
        # confuses them would pass on the wrong one.
        self.revisions: list[tuple[int, int, str]] = []
        # Every message rewrite ASKED for, including the ones that found nothing to rewrite. The
        # pair works like `shuts` and `shut_calls`: a test saying "the edit was shown" wants
        # `revisions`, and one saying "it tried and the message was gone" wants this.
        self.revise_calls: list[tuple[int, int]] = []
        # Raised instead of rewriting, for the path where Discord refuses the edit. No note hands
        # a claim back for this, so what it pins is that the delivery is retried, not swallowed.
        # Only for a thread that is there: one that is gone is not found first (#340).
        self.revise_error: Exception | None = None
        # The new name, recorded only when it CHANGED. Sound for a test asserting a rename happened,
        # and useless for one asserting it did not - see `names_given`.
        self.renames: list[tuple[int, str]] = []
        # Every name handed down, whether or not it differed from the one the thread had. This is
        # what a test about an UNCHANGED title can use: the decision not to spend a rename belongs
        # to the real gateway, which an integration test against this fake never reaches, so the
        # most such a test can honestly say is which name the sync computed and passed on.
        self.names_given: list[tuple[int, str]] = []
        # Where the thread ENDED UP, recorded only when it moved. A test asking whether a thread
        # is shut wants this one.
        self.shuts: list[tuple[int, bool]] = []
        # Every time Discord was ASKED, whether or not the answer changed anything and whether or
        # not it was refused. The two are not the same question, and a test meaning to say "this
        # cost no Discord call" cannot use the one above: shutting a thread that is already shut
        # records nothing there, so the assertion passes whether the call was made or not.
        self.shut_calls: list[tuple[int, bool]] = []
        # Issue #185. Every thread asked whether it is archived, every archive asked for, and every
        # one that changed something - paired like `shut_calls` and `shuts`: a test saying "this
        # cost no Discord call" wants the first two, and one saying "it ended archived" the last.
        self.asked_if_archived: list[int] = []
        self.archive_calls: list[int] = []
        self.archived_again: list[int] = []
        # Raised instead of the edit that archives a thread, once it has been found awake - a
        # refusal, an outage, a thread deleted just after the write - for the path that logs
        # whatever Discord answered and steps over it rather than failing a write that has
        # already landed. One already archived needs no edit, so nothing raises it (#311).
        self.archive_error: Exception | None = None
        self.deleted: list[int] = []
        self.unarchived: list[int] = []
        # Set by a test that needs the next thread creation to fail the way a Discord outage
        # would, so what happens to everything queued behind it can be observed.
        self.fail_next_create = False
        # And for posting into a thread. Its own switch because issue #103 makes a refused
        # post mean something no other one does: `/log_conversation` announces itself before
        # it arms anything, so a thread that will not take the notice is a conversation that
        # must not be captured. Only for a thread that is there, as `revise_error` (#340).
        self.post_error: Exception | None = None
        # The same for shutting, which is a separate permission on Discord's side: a server can
        # let this bot open and edit threads and not let it close one.
        self.fail_next_shut = False
        # A server that will never let it close one, which is a different thing: no amount of
        # waiting grants a permission, and a caller with nobody to tell has to stop asking.
        self.refuses_every_shut = False
        # A bot that has lost Manage Threads, held to Discord's whole rule: it can neither shut nor
        # reopen a thread, and nor can it unarchive a LOCKED one to write in it, which only Manage
        # Threads may do. Its own switch rather than part of the one above because tests written
        # before it lean on writing into a locked thread while shuts are refused; issue #198's
        # review found one asserting a line production could never post, which this is for.
        self.lacks_manage_threads = False
        # Discord refusing to show the bot a thread at all. Its own switch because a refusal there
        # means something different from every other one: the answer is unknown rather than no,
        # and a caller that read it as no would let go of a live thread. Every method the real
        # gateway starts with `_thread` raises it before anything else, through `_thread` below
        # (#311, #340). `delete` steps over it, as the real one does. The real gateway only asks
        # Discord for a thread discord.py has not cached, and an archived thread never is; this
        # fake caches nothing, so the switch means none is.
        self.refuses_every_lookup = False
        # Every thread whose channel was asked about, so a test can say a second run asked
        # nothing because the first wrote the answer down.
        self.lookups: list[int] = []
        # And for rewriting a thread that already exists, which is what a card that moves after
        # its first mirror needs. It waits for an update that would reach Discord: one to a
        # thread that is gone is not found first, and leaves it set (#340).
        self.fail_next_update = False
        # A server that will never accept a rewrite, which is what a deleted channel, a bot
        # removed from the guild and a revoked permission all look like from here. A thread that
        # is gone is still not found first (#340).
        self.refuses_every_update = False
        # Servers this bot has been removed from, which is not the same as a permission it was
        # never given even though Discord answers both the same way.
        self.removed_from: set[int] = set()
        # Who is in which server, for the board link's second question. Found reviewing #201.
        # Nobody unless a test says so; `member_lookup_fails` stands for Discord not answering.
        self.members: dict[tuple[int, int], object] = {}
        self.member_lookup_fails: Exception | None = None
        # Opening the thread and writing the first message in it are two Discord calls and two
        # permissions, so the second can be refused on its own. The thread is real by then, and
        # the real gateway hands its id back with the failure so the row can point at it.
        self.fail_next_first_message = False
        # Issue #229. Messages posted wherever a command was run, which may be a plain channel
        # rather than a thread, as (channel, content). Kept apart from `posts`, which fifty tests
        # read as messages INTO threads.
        self.channel_posts: list[tuple[int, str]] = []
        # Raised instead of posting, for somewhere that has gone or will not take the message.
        self.channel_post_error: Exception | None = None
        self._next_id = 1000

    def _drawn(self, panel: Panel) -> str:
        """Build the panel for real, check what came out, and answer with what a reader reads.

        The building is the point and it is not free ceremony. Every recorded write in this suite
        is a string, so without this the adapter that turns a panel into components would be the
        riskiest code in the project and three thousand tests would run without once executing it,
        covered only by its own unit tests and never by the shapes the renderers actually build.

        So the fake does strictly MORE than production: it builds the view, holds it against the
        limits Discord enforces, throws it away, and records the text. That is the only direction
        a stand-in may differ in, and it turns the whole suite into a fuzzer for the adapter.

        What is recorded is `panel.text`, which is a reading order rather than a wire format. An
        assertion spanning two blocks is asserting on something nothing produces.
        """
        content, view = as_message(panel)
        if view is not None:
            assert view.content_length() <= PANEL_BUDGET, "a panel too long for Discord"
            assert parts_in(view) <= 40, "more components than Discord will take"
            assert words(view) == [block.text for block in panel.trimmed().blocks], (
                "the view and the panel disagree about what was said"
            )
            content = panel.trimmed().text
        else:
            # Issue #269. Content is held to its own, smaller limit, which no test checked.
            # Measured before `as_message` cuts it: a plain panel that only fits once cut is a
            # message somebody reads the end of, so a test that sends one should fail here.
            assert content is not None
            assert len(panel.trimmed().text) <= MESSAGE_LIMIT, "plain text too long for a message"
        self.panels.append(panel)
        return content

    def _allocate(self) -> int:
        self._next_id += 1
        return self._next_id

    async def create(
        self, *, channel_id: int, name: str, panel: Panel, notify: Notify = None
    ) -> ThreadHandle:
        content = self._drawn(panel)
        if self.fail_next_create:
            self.fail_next_create = False
            raise DiscordGatewayError("Discord refused to create a thread")

        thread_id = self._allocate()
        message_id = self._allocate()
        thread = FakeThread(
            thread_id=thread_id,
            channel_id=channel_id,
            name=truncate_thread_name(name),
            messages={} if self.fail_next_first_message else {message_id: content},
            metadata_message_id=None if self.fail_next_first_message else message_id,
        )
        self.threads[thread_id] = thread
        self.created.append(thread)
        self.allowed.append(("create", thread_id, content, notify))
        if self.fail_next_first_message:
            self.fail_next_first_message = False
            raise ThreadStartedEmptyError(
                "Discord refused to post the first message", thread_id=thread_id
            )
        return ThreadHandle(thread_id=thread_id, message_id=message_id)

    async def update(
        self,
        *,
        thread_id: int,
        message_id: int | None,
        name: str,
        panel: Panel,
        notify: Notify = None,
    ) -> ThreadHandle:
        content = self._drawn(panel)
        self._thread(thread_id)
        if self.refuses_every_update:
            raise DiscordPermissionError("Discord will not let the bot write in that channel")
        if self.fail_next_update:
            self.fail_next_update = False
            raise DiscordGatewayError("Discord refused to update the thread")

        thread = self._wake(thread_id)
        self.updates.append(thread_id)
        self.allowed.append(("update", thread_id, content, notify))

        wanted = truncate_thread_name(name)
        # Recorded whatever happens next, which `renames` below is not. A test saying "it did
        # not try to rename this" cannot use that one: a rename to the name a thread already
        # has records nothing there, so the assertion passes whether the name was handed over
        # or not - and the decision it looks like it is testing belongs to the REAL gateway,
        # which an integration test running against this never reaches. What this can show is
        # the name the sync computed and handed down, which is what `names_given` is for.
        #
        # `shut_calls` beside `shuts` is the same pair for the same reason.
        self.names_given.append((thread_id, wanted))
        if thread.name != wanted:
            thread.name = wanted
            self.renames.append((thread_id, wanted))

        if message_id is None or message_id not in thread.messages:
            message_id = self._allocate()
        thread.messages[message_id] = content
        thread.metadata_message_id = message_id
        return ThreadHandle(thread_id=thread_id, message_id=message_id)

    async def is_in(self, guild_id: int) -> bool:
        """In every server, unless a test says otherwise. Set False to stand for a bot that has
        been removed, which Discord reports as the same refusal as a missing permission."""
        return guild_id not in self.removed_from

    async def member(self, *, guild_id: int, user_id: int) -> object | None:
        if self.member_lookup_fails is not None:
            raise self.member_lookup_fails
        return self.members.get((guild_id, user_id))

    async def set_shut(self, *, thread_id: int, shut: bool) -> None:
        self.shut_calls.append((thread_id, shut))
        # The real gateway's order. It looks the thread up first, so a deleted one is gone before
        # anything is refused. A thread already as asked gets no edit, and only an edit can be
        # refused.
        thread = self._thread(thread_id)
        if thread.locked == shut and thread.archived == shut:
            return
        if self.refuses_every_shut or self.lacks_manage_threads:
            raise DiscordPermissionError("Discord will not let the bot close the thread")
        if self.fail_next_shut:
            self.fail_next_shut = False
            raise DiscordGatewayError("Discord refused to close the thread")
        # One edit setting both, the way the real gateway does it. Moving them together here is
        # what makes a test able to catch a caller that leaves a thread archived and unlocked,
        # which is the pairing that quietly reopens on the next reply.
        thread.archived = shut
        if thread.locked != shut:
            thread.locked = shut
            self.shuts.append((thread_id, shut))

    async def channel_of(self, *, thread_id: int) -> int | None:
        """Where a thread is, from the channel it was created in.

        The fake already records that and never changes it, which is the real constraint: a
        thread's channel is fixed at birth. A thread nobody has answers None rather than raising,
        the way the real gateway does.
        """
        self.lookups.append(thread_id)
        try:
            return self._thread(thread_id).channel_id
        except ThreadNotFoundError:
            return None

    async def is_archived(self, *, thread_id: int) -> bool:
        """Whether a thread is archived. One nobody has is not, the way the real gateway answers."""
        self.asked_if_archived.append(thread_id)
        try:
            return self._thread(thread_id).archived
        except ThreadNotFoundError:
            return False

    async def archive(self, *, thread_id: int) -> None:
        """Archive a thread and leave its lock alone, the way the real gateway does.

        Looked up first, as there: a thread that is gone is not found, one already archived gets
        no edit, and only the edit can be refused (#311).
        """
        self.archive_calls.append(thread_id)
        thread = self._thread(thread_id)
        if thread.archived:
            return
        if self.archive_error is not None:
            raise self.archive_error
        thread.archived = True
        self.archived_again.append(thread_id)

    async def post(self, *, thread_id: int, panel: Panel, notify: Notify = None) -> int:
        content = self._drawn(panel)
        self._thread(thread_id)
        if self.post_error is not None:
            raise self.post_error
        thread = self._wake(thread_id)
        message_id = self._allocate()
        thread.messages[message_id] = content
        self.posts.append((thread_id, content))
        self.allowed.append(("post", thread_id, content, notify))
        return message_id

    async def post_in_channel(self, *, channel_id: int, panel: Panel, notify: Notify = None) -> int:
        """A message wherever a command was run: a channel, or a thread in one. Issue #229.

        A thread this fake knows is woken first and keeps the message, the way `post` does it. Any
        other id is taken to be a channel, which this fake does not otherwise model.
        """
        content = self._drawn(panel)
        if self.channel_post_error is not None:
            raise self.channel_post_error
        message_id = self._allocate()
        if channel_id in self.threads:
            self._wake(channel_id).messages[message_id] = content
        self.channel_posts.append((channel_id, content))
        self.allowed.append(("post_in_channel", channel_id, content, notify))
        return message_id

    async def revise(self, *, thread_id: int, message_id: int, panel: Panel) -> bool:
        """Rewrite one message, answering whether it was still there to rewrite.

        Woken BEFORE the message is looked for, the way the real gateway does it: Discord refuses
        every edit to an archived thread, so the wake is not conditional on the message existing.
        A test asserting the thread was reopened must hold either way.

        No `allowed` entry, and that is the assertion worth having rather than an omission. `revise`
        takes no allow-list because Discord notifies nobody for an edit whatever it says, so a test
        can show an edit rang nobody by watching that `allowed` did not grow.
        """
        content = self._drawn(panel)
        self._thread(thread_id)
        if self.revise_error is not None:
            raise self.revise_error
        thread = self._wake(thread_id)
        self.revise_calls.append((thread_id, message_id))
        if message_id not in thread.messages:
            return False
        thread.messages[message_id] = content
        self.revisions.append((thread_id, message_id, content))
        return True

    def forget_message(self, thread_id: int, message_id: int) -> None:
        """Somebody deleted the message in Discord. A test helper, on no Protocol."""
        self.threads[thread_id].messages.pop(message_id, None)

    def go_quiet(self, thread_id: int) -> None:
        """What Discord does to a thread after a quiet week: archives it and leaves it unlocked. A
        test helper, on no Protocol."""
        self.threads[thread_id].archived = True

    async def delete(self, *, thread_id: int) -> None:
        # The real one logs a refused lookup and goes on, as it does any gateway error: nobody
        # will write to a thread it was asked to remove.
        if self.refuses_every_lookup:
            return
        thread = self.threads.pop(thread_id, None)
        if thread is not None:
            self.deleted.append(thread_id)

    def _wake(self, thread_id: int) -> FakeThread:
        """Find a thread, unarchiving it the way the real gateway does before it writes.

        Discord rejects writes to an archived thread, and archives one on its own once it goes
        quiet, so every write path reopens it first.
        """
        thread = self._thread(thread_id)
        if thread.archived:
            if thread.locked and self.lacks_manage_threads:
                # Discord's rule: a LOCKED thread can be unarchived only by somebody who may manage
                # threads. See `lacks_manage_threads`.
                raise DiscordPermissionError("only Manage Threads may unarchive a locked thread")
            thread.archived = False
            self.unarchived.append(thread_id)
        return thread

    def _thread(self, thread_id: int) -> FakeThread:
        """The thread behind an id, looked up the way the real gateway's `_thread` does.

        `refuses_every_lookup` first, since it stands for every lookup being refused, whatever is
        there; then a thread that is not there (#311). The write paths start here too, ahead of
        their own failure switches, so a thread that is gone is not found whatever they are set to
        (#340).
        """
        if self.refuses_every_lookup:
            raise DiscordPermissionError("Discord will not let the bot see that thread")
        thread = self.threads.get(thread_id)
        if thread is None:
            raise ThreadNotFoundError(f"Thread {thread_id} is not reachable")
        return thread

    def metadata_of(self, thread_id: int) -> str:
        thread = self.threads[thread_id]
        assert thread.metadata_message_id is not None
        return thread.messages[thread.metadata_message_id]


def post_failing_for(thread_id, real_post):
    """A `post` that raises for one thread and behaves for every other.

    What a thread somebody deleted between two deliveries looks like from here.
    """

    async def post(**kwargs):
        if kwargs["thread_id"] == thread_id:
            raise ThreadNotFoundError("somebody deleted the thread")
        return await real_post(**kwargs)

    return post
