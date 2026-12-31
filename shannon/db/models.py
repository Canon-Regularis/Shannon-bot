from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from shannon.db.base import Base, TimestampMixin, varchar_enum
from shannon.domain.enums import (
    ActorRole,
    DeliveryStatus,
    ObjectType,
    Priority,
    Status,
    VerificationPurpose,
)
from shannon.domain.json import JsonObject

_LIVE_STATUSES = ", ".join(f"'{status.value}'" for status in DeliveryStatus.live())

# How much of a tracked item's text the row will hold; text from elsewhere is cut to fit
# before it is written. GitHub caps an issue title at 256, but a project board's draft card
# has no cap at all, and a Status column is whatever somebody typed.
TITLE_WIDTH = 512
URL_WIDTH = 512
COLUMN_WIDTH = 128

# Discord's own ceiling on a message is 4000 characters, so this cuts nothing Discord carried.
TRANSCRIPT_LINE_WIDTH = 4000
# A Discord global name and a per-server nickname are 32 characters each; the rest is slack.
DISPLAY_NAME_WIDTH = 128
# What `/remind` takes as its message. The command's own option is held to this by Discord, so
# the column cuts nothing a command could carry (issue #229).
REMINDER_MESSAGE_WIDTH = 500


class Repository(TimestampMixin, Base):
    __tablename__ = "repositories"
    __table_args__ = (
        UniqueConstraint("discord_guild_id", name="uq_repositories_discord_guild_id"),
        UniqueConstraint("github_repo_id", name="uq_repositories_github_repo_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    github_repo_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    repo_name: Mapped[str] = mapped_column(String(255), nullable=False)
    repo_url: Mapped[str] = mapped_column(String(512), nullable=False)
    discord_guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Null reads as no evidence rather than as public: nothing can invent the answer for a row
    # written before the column existed. Rewritten from the repository object on every sync, so
    # it corrects itself on the next delivery rather than needing a backfill.
    private: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # The GitHub account id of the repository's owner, beside the name because only the id tells a
    # renamed account from a different one. Found reviewing #201: a repository transferred to
    # another account kept a board stored as its own owner's, so the next poll read the NEW
    # owner's board of the same number. Null until somebody says - every row written before the
    # column - and learned from the next delivery, the way `private` is.
    github_owner_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # The project board mirrored into this repository's server, by the number in its URL. Null
    # means none, which is what every row written before this was and needs no backfill.
    project_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Who owns that board, where it is not this repository's own owner. Null means it is. A board
    # number is a sequence GitHub keeps per account, so the pair addresses a board and neither
    # half does alone - which is why this is stored beside the number rather than derived. Null
    # follows the repository through a rename; a move to ANOTHER account writes the old owner in
    # here on the way, so the board stays where it was linked - see `follow_rename`.
    project_owner: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The Discord member whose GitHub authorisation this board's own reads are made under. Issue
    # #170. Null means nobody has authorised one, and that reads as a board that cannot be read -
    # which is also how the shared token was retired without a special case anywhere: every row
    # that existed before this column arrived is null, so every board waits for somebody to
    # authorise it rather than quietly carrying on under one account's credential.
    #
    # The member rather than the credential, so that revoking an authorisation is one delete and
    # cannot leave a board pointing at a row that is gone.
    project_linked_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # passive_deletes hands cascading to the database FKs, so deleting a repository does not
    # need every child row loaded into the session first.
    #
    # These relationships, and the ones on the models below, exist only for an ORM
    # `session.delete`. Production never does one: /unregister issues a Core DELETE and relies
    # on each FK's ON DELETE CASCADE. Rows are fetched through their stores, so nothing reads
    # these attributes, and `raise` makes a read fail every time. The default lazy load would
    # quietly return a parent already in the identity map, which a test that added it would see,
    # and raise MissingGreenlet in production, where it was never loaded. Issue #268.
    channel_mappings: Mapped[list[ChannelMapping]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        lazy="raise",
        passive_deletes=True,
    )
    tracked_items: Mapped[list[TrackedItem]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        lazy="raise",
        passive_deletes=True,
    )


class ChannelMapping(TimestampMixin, Base):
    __tablename__ = "channel_mappings"
    __table_args__ = (
        UniqueConstraint("repository_id", "object_type", name="uq_channel_mappings_repo_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    repository_id: Mapped[int] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    object_type: Mapped[ObjectType] = mapped_column(
        varchar_enum(ObjectType, "object_type"), nullable=False
    )
    discord_channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)

    # Never read: see the comment on Repository's relationships.
    repository: Mapped[Repository] = relationship(back_populates="channel_mappings", lazy="raise")


class TrackedItem(TimestampMixin, Base):
    __tablename__ = "tracked_items"
    __table_args__ = (
        # What stops a repeated webhook creating a second Discord thread.
        UniqueConstraint(
            "repository_id",
            "github_object_type",
            "github_object_id",
            name="uq_tracked_items_repo_type_object",
        ),
        # Comments and reviews are looked up by number, and the unique constraint above leads
        # with repository_id, so without this the planner scans every item in the repository.
        Index("ix_tracked_items_repo_number", "repository_id", "github_object_number"),
        # Every workflow command resolves the item from the thread it was run in, and `/label`
        # does it per keystroke inside the three seconds Discord allows an autocomplete.
        Index("ix_tracked_items_discord_thread_id", "discord_thread_id"),
        # The sweep that lets go of a whole channel's threads searches by this and nothing else.
        Index("ix_tracked_items_discord_channel_id", "discord_channel_id"),
        # Issue #289. A pull request stacked on another targets that one's branch, so finding
        # the layer above or below in a chain GitHub does not keep is a search by branch name.
        Index("ix_tracked_items_repo_head_ref", "repository_id", "pr_head_ref"),
        Index("ix_tracked_items_repo_base_ref", "repository_id", "pr_base_ref"),
        # And every layer of one stack, for the reconcile and for the block's links.
        Index("ix_tracked_items_repo_stack", "repository_id", "stack_number"),
        # A layer is placed whole or not at all: a stack number with no place in it cannot be
        # drawn, and a place outside the stack's size is no place.
        CheckConstraint(
            "stack_number IS NULL OR ("
            "stack_position IS NOT NULL AND stack_size IS NOT NULL AND stack_native IS NOT NULL"
            " AND stack_position BETWEEN 1 AND stack_size)",
            name="stack_whole",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    repository_id: Mapped[int] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    github_object_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    github_object_type: Mapped[ObjectType] = mapped_column(
        varchar_enum(ObjectType, "object_type"), nullable=False
    )
    github_object_number: Mapped[int] = mapped_column(nullable=False)
    github_url: Mapped[str] = mapped_column(String(URL_WIDTH), nullable=False)
    title: Mapped[str] = mapped_column(String(TITLE_WIDTH), nullable=False)
    # GitHub's word for an issue or a pull request: open, closed or merged. A draft card has none,
    # so a ticket's row says where the card stands on its board instead - open, archived or deleted,
    # `CardState`, written by the poller. A ticket's own sync writes `open` over it, which is why a
    # card coming back is held out of its sync until its thread has reopened. Issue #198.
    github_state: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    discord_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    discord_thread_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Which channel the item's thread is in; the channel mapping cannot answer it, because
    # `/set_channel` leaves existing threads where they were. Here so a deleted channel can let
    # go of the threads inside it, which Discord reports only while discord.py has them cached.
    discord_channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Which delivery last wrote this item, in the order deliveries reached this bot. The
    # staleness guard compares it when two deliveries carry the same `updated_at`, which GitHub
    # stamps to the second and so they routinely do. Null for a write from a command or the board.
    last_delivery_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Which label names a reader has been shown, not which labels the item has. Written by a
    # POSTED block and by a tag line that was said, never by an edit, because Discord tells a
    # reader nothing about an edit. Cleared with the pointer; null means no evidence.
    shown_labels: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    # Issue #182. The board fields a reader has last been SHOWN for a card, as {name: text}, so a
    # poll can tell what moved. Tickets only; null for everything else, which reaches its thread
    # from its own webhooks and has no board fields to compare.
    #
    # One JSON column rather than a column each. The set of fields is the board owner's to change -
    # they can add an `Area` this afternoon - and a column apiece means a migration every time
    # somebody does. The values are the board's own text, which is also what the block shows, so a
    # comparison here and a row there cannot disagree about what a field says.
    #
    # **Null means never seen, and that is what keeps the first poll after this shipped silent.**
    # Every card on a board would otherwise look like nine fields changing at once. An empty object
    # is a different answer and means seen with nothing set.
    shown_fields: Mapped[JsonObject | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # Issue #163. Which kinds of line this item's thread asked for with `/track`, as {kind: on}.
    # Only what somebody chose is written: a kind with no key follows `domain.tracking.DEFAULTS`
    # as they stand when a line is decided, so a changed default reaches every thread that never
    # said. On the item rather than its thread pointer, so the choice outlives a thread that is
    # rebuilt or moved. JSON for `shown_fields`' reason: a kind added later needs no migration.
    tracking: Mapped[JsonObject] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    # The lock this bot last set on the thread it points at. Null means it has not set one, and
    # it is cleared when the pointer moves, because a replacement thread starts open. Asking
    # Discord on every delivery instead would retry a refused permission for ever. A ticket's is
    # set when its card is archived and lifted when the card comes back. Issue #198.
    discord_thread_locked: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[Status] = mapped_column(
        varchar_enum(Status, "item_status"), nullable=False, default=Status.NOT_REVIEWED
    )
    priority: Mapped[Priority] = mapped_column(
        varchar_enum(Priority, "item_priority"), nullable=False, default=Priority.UNSET
    )
    github_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The board column as of the last poll, null if never seen. The poller compares against
    # this rather than `status`, which cannot tell a card that has just been dragged from one
    # that sat still while somebody set the status from Discord.
    project_column: Mapped[str | None] = mapped_column(String(COLUMN_WIDTH), nullable=True)

    # The board card this item is wrapped by, for writing its column back. Null means no
    # card has been seen for it, which is every row until a poll pairs the two: GitHub's REST
    # API answers no per-item project lookup, so the poller reading a board whole is the only
    # place in this project where a card id and an item are ever in scope together.
    #
    # BigInteger because these share a space with content ids, which already exceed 2**31 in
    # the fixtures. No unique index: a card id is unique per board, and that stops being true
    # the day a repository carries two.
    project_item_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # A pull request's base and head branches, as of its last delivery. Null until one arrives
    # after migration 0041, and on an issue for good. The head is kept only for a branch in this
    # same repository, because a fork's branch name means nothing here. Issue #289. Chains are
    # found by both.
    pr_base_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    pr_head_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Whether its payload named a GitHub stack. Written as soon as one does, by any sync, and taken
    # back only by a lifecycle delivery that names none, since a read may leave the stack off. A row
    # naming one is in no chain, even before it is placed in the stack: the layers of a stack
    # target each other's branches too.
    pr_names_stack: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Where this pull request sits in a merge stack, or all null for one that is in none.
    # Written only by the stack service under the stack's lock, never by a sync: from GitHub's list
    # of the whole stack where it could be read, and otherwise from the pull request's own payload,
    # for a join or a move to another stack only. A layer that merges or closes keeps its place as
    # history. For a chain, whose number is its bottom pull request, it is worked out
    # from the rows: a merged or closed layer keeps its place while an open one stands on it, and
    # once nothing in the chain is open.
    stack_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # One-based, and 1 is the bottom.
    stack_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stack_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # True for a stack GitHub keeps, False for a chain found by branch names.
    stack_native: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Raised by one on every write to the four above, and on every redraw a write owes another
    # layer's block; the block records the revision it last showed. A layer whose block shows an
    # older revision is owed a redraw, which a later delivery pays if this one is cut short. Every
    # write is made only over the revision its plan read, so a reconcile that lost a race writes
    # nothing.
    stack_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    stack_shown_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    # Raised by one only when a place in a GitHub stack is written or forgotten. The line said for a
    # change is keyed on it and on what the line says, so a retry against the same answer from
    # GitHub repeats nothing, even after another reconcile has owed this block a redraw or written
    # it into a chain in between. A chain says no such line.
    stack_place_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    # False once a list of the stack was read without this layer, or the stack answered 404, while
    # its row still read open, or, with no list to read, once another layer's own payload took its
    # exact place: it left, or it merged and its own delivery is on the way, and only that delivery
    # can say which. It keeps its place meanwhile, and the other layers' blocks leave it out until
    # a list holds it.
    stack_listed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    # The thread the stack service last saw this layer in, written with every write to its place.
    # The other layers' blocks link that thread, so once `discord_thread_id` differs (a deleted
    # thread opened again, a thread moved to another channel), the next read of the stack makes
    # their blocks owed a redraw.
    stack_thread_seen: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # The newest delivery of this pull request that reads its stack, by GitHub's `updated_at`
    # and then the queue's number, as `last_delivery_id` is for the whole row. Only a payload no
    # newer one has overtaken is believed about leaving a stack. `last_delivery_id` is no guide
    # there: a label or a review request moves it and never reads the stack. Only ever raised.
    stack_payload_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    stack_payload_delivery_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Never read: see the comment on Repository's relationships.
    repository: Mapped[Repository] = relationship(back_populates="tracked_items", lazy="raise")
    # Nothing reads this either: assignments are fetched through ItemAssignmentStore, one role
    # at a time.
    assignments: Mapped[list[ItemAssignment]] = relationship(
        back_populates="tracked_item",
        cascade="all, delete-orphan",
        lazy="raise",
        passive_deletes=True,
    )


class ItemAssignment(TimestampMixin, Base):
    __tablename__ = "item_assignments"
    __table_args__ = (
        UniqueConstraint(
            "tracked_item_id",
            "github_username",
            "role_type",
            name="uq_item_assignments_item_user_role",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tracked_item_id: Mapped[int] = mapped_column(
        ForeignKey("tracked_items.id", ondelete="CASCADE"), nullable=False
    )
    github_username: Mapped[str] = mapped_column(String(255), nullable=False)
    # Its own copy rather than a read through `user_links`: this records who GitHub said was
    # asked, whether or not anybody has linked them, and the ping path resolves from it long
    # after the payload that made it has gone.
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    role_type: Mapped[ActorRole] = mapped_column(
        varchar_enum(ActorRole, "actor_role"), nullable=False
    )
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When GitHub says the request was made, on GitHub's clock rather than ours. It is the only
    # thing that can tell a request made again from the same request arriving twice, or stop a
    # review closing a request that came after it. Null reads as no evidence.
    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the review was submitted, on GitHub's clock. The row is kept rather than removed so a
    # delivery captured before the review and retried after it cannot resurrect the request and
    # ping somebody to review what they just approved. Cleared by a request newer than the review.
    fulfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Never read: see the comment on Repository's relationships.
    tracked_item: Mapped[TrackedItem] = relationship(back_populates="assignments", lazy="raise")


class MirroredNote(TimestampMixin, Base):
    """A note, or a one-off line, already posted into an item's thread.

    The queue is at-least-once: a delivery whose status could not be written is handled again
    once its lease expires. Every other handler is idempotent under that on its own; posting a
    note is not, so the claim goes in before the post, never after.
    """

    __tablename__ = "mirrored_notes"
    __table_args__ = (
        UniqueConstraint("tracked_item_id", "note_key", name="uq_mirrored_notes_item_note"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tracked_item_id: Mapped[int] = mapped_column(
        ForeignKey("tracked_items.id", ondelete="CASCADE"), nullable=False
    )
    # What was claimed, by kind and id: `comment:123`, `review:123`, `review-comment:123`, or a
    # one-off line such as `commit:<sha>`, `label:<n>`, `dismissed:<review id>` or
    # `approved:<sha>`, that last with `:<n>` after it where n of the pull request's reviews were
    # dismissed or asked for changes. GitHub numbers comments and reviews separately and they
    # collide, so the kind belongs in the key rather than in a column nothing would think to
    # filter on.
    note_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # The Discord message this note was posted as, so an edit on GitHub can be mirrored onto it
    # rather than posted again underneath (issue #165).
    #
    # Nullable with no backfill, on the pattern `0019`, `0026` and `0027` set. Null means the note
    # was mirrored before this column existed: the id the post returned was thrown away and cannot
    # be recovered, because GitHub's comment carries no record of which Discord message holds it.
    # An edit for such a row has nothing to point at and says so. It self-heals - every note
    # mirrored from now on records one.
    #
    # BigInteger because a Discord snowflake is past 2**31, the same reason every other id column
    # here is one.
    discord_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class WebhookEvent(Base):
    """A delivery GitHub handed us, and how far we have got with it.

    A queue rather than a log: GitHub never redelivers a failed webhook and gives up on one that
    takes more than ten seconds, so the body is kept here and the work happens behind the
    response.
    """

    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint("github_delivery_id", name="uq_webhook_events_github_delivery_id"),
        # The lease reads `next_attempt_at IS NULL OR next_attempt_at <= now()`, which no index
        # can answer as a condition: an index leading on status fell back to a full table scan
        # once a few hundred deliveries were backing off. Partial, so it stays small.
        Index(
            "ix_webhook_events_live",
            "id",
            # Built from the enum, in `live()`'s order, so a sixth state cannot leave the
            # index behind. Alembic ignores an index's WHERE clause, so test_migrations cannot
            # see this; test_the_live_index_covers_exactly_the_live_statuses reads pg_indexes.
            postgresql_where=text(f"status IN ({_LIVE_STATUSES})"),
        ),
        # Pruning has to find the slice past the retention window without reading the rest.
        Index("ix_webhook_events_processed_at", "processed_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    github_delivery_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # What the delivery is about, from `github.webhooks.subjects`: while one worker holds a
    # delivery, no other takes one with the same subject. Null is leased in any order: a row from
    # before the column, or a body that names nothing. Issue #215.
    subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # `varchar_enum` renders a plain VARCHAR(32) and emits no CHECK constraint.
    status: Mapped[DeliveryStatus] = mapped_column(
        varchar_enum(DeliveryStatus, "delivery_status"), nullable=False
    )

    # Nullable so the migration applies to a live table with nothing to backfill; the lease
    # requires a body, so older rows are never picked up. Without none_as_null SQLAlchemy stores
    # Python None as the JSON value `null`, which IS NOT NULL happily matches.
    payload: Mapped[JsonObject | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    attempts: Mapped[int] = mapped_column(nullable=False, server_default="0", default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Held by whichever worker is on this row. A worker that dies leaves the lease to expire
    # rather than stranding the delivery in PROCESSING forever.
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserLink(TimestampMixin, Base):
    """Maps a GitHub login to a Discord account within one guild.

    Reviewer pinging needs somewhere to read `discord_user_id` from before an assignment row
    exists.
    """

    __tablename__ = "user_links"
    __table_args__ = (
        UniqueConstraint("discord_guild_id", "github_username", name="uq_user_links_guild_github"),
        UniqueConstraint("discord_guild_id", "discord_user_id", name="uq_user_links_guild_discord"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    discord_guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    github_username: Mapped[str] = mapped_column(String(255), nullable=False)
    # Who that login belonged to when it was linked. GitHub frees a name the moment it is
    # renamed or deleted and lets anybody take it, so the name alone points at whoever holds it
    # now. Null reads as no evidence rather than as an answer.
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    discord_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


class MutedMember(TimestampMixin, Base):
    """One member of one server who asked this bot not to notify them.

    The row is the fact: an absent row reads as pinged, so there is nothing to backfill. Its own
    table because `UserLinkStore.link` replaces the `user_links` row whenever the linked login
    changes, which would silently forget a preference kept there. Muting keeps the mention in the
    thread and takes away only the notification, unlike `quiet_metadata`, which strips the
    mention itself.
    """

    __tablename__ = "muted_members"
    __table_args__ = (
        UniqueConstraint(
            "discord_guild_id", "discord_user_id", name="uq_muted_members_guild_discord"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    discord_guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    discord_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


class BoardAuthorization(TimestampMixin, Base):
    """A GitHub authorisation somebody granted so this server could reach their project board.

    Issue #170, and the first credential this project stores. Everything else it holds about a
    person is a fact ABOUT them - a login, an id, a preference - which is bad enough to lose; this
    is a thing that ACTS as them, so it is the one column in the schema that is encrypted. The key
    lives in the environment and never in here, which is what makes a stolen dump of this table
    worth nothing on its own.

    Its own table, on the reasoning `MutedMember` above sets out: `repositories` is rewritten by
    several commands and a credential kept there would be forgotten by one of them one day. It also
    keeps the lifetimes apart - unlinking a board destroys the authorisation, where a repository
    outlives both.

    Keyed on the DISCORD member, one row per person per server, because that is how both readers
    reach it. A card move asks "may this member write as themselves". A poll asks "whose
    authorisation does this board read under", and answers it through the member recorded on the
    board's own row - see `Repository.project_linked_by` - rather than through the board's owner.

    Keying on the owner instead was the first design and it was wrong in a way worth recording.
    A token granted by account X does read any board X owns, so it looks sound; but
    `mirroring` only refuses two repositories sharing the SAME board, so two servers may
    link two DIFFERENT boards both owned by X. Keyed on X, one server's board would then be read
    under the other server's member's credential - a credential used across a tenancy boundary,
    which is the exact thing this table exists to prevent.
    """

    __tablename__ = "board_authorizations"
    __table_args__ = (
        UniqueConstraint(
            "discord_guild_id", "discord_user_id", name="uq_board_authorizations_guild_discord"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    discord_guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Who granted it. Both lookups arrive here: a card move by the member running the command, a
    # poll by the member named on the board's row.
    discord_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # The account GitHub said it was, never one anybody typed. The login is here for a log line
    # and a reply to read; the id is what anything decides on, because GitHub frees a name the
    # moment it is renamed and lets somebody else take it.
    github_login: Mapped[str] = mapped_column(String(255), nullable=False)
    github_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # The OAuth token, encrypted. Text rather than bytes because a Fernet token is already
    # URL-safe base64, and a column somebody might read by hand should not also need decoding by
    # hand to be recognised as ciphertext.
    secret: Mapped[str] = mapped_column(Text, nullable=False)


class TeamLink(TimestampMixin, Base):
    """Maps a GitHub team to a Discord role within one guild.

    One uniqueness rule, unlike `user_links`: a slug maps to one role, but several teams may
    point at the same Discord role.
    """

    __tablename__ = "team_links"
    __table_args__ = (
        UniqueConstraint("discord_guild_id", "github_team", name="uq_team_links_guild_team"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    discord_guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    github_team: Mapped[str] = mapped_column(String(255), nullable=False)
    discord_role_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


class GitHubInstallation(TimestampMixin, Base):
    """Which App installation covers one GitHub account.

    An installation is on an ACCOUNT rather than on a repository: install it on `octocat` and it
    covers whichever of that account's repositories were granted, so the route from a Discord
    server to a token is guild, then repository, then owner, then here. A fast path rather than
    the source of truth: the resolver falls back to asking GitHub, so a stale row costs a request.
    """

    __tablename__ = "github_installations"
    __table_args__ = (
        UniqueConstraint("installation_id", name="uq_github_installations_installation_id"),
        UniqueConstraint("account_login", name="uq_github_installations_account_login"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    installation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Stored lowercased: GitHub echoes back whatever case a payload was written with, so a
    # case-sensitive lookup would miss its own row.
    account_login: Mapped[str] = mapped_column(String(255), nullable=False)
    account_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # GitHub suspends an installation rather than deleting it when somebody pauses the App, and
    # the token mint fails while it is suspended.
    suspended: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))


class IdentityVerification(TimestampMixin, Base):
    """One outstanding "prove who you are on GitHub" link, and the only thing tying it back.

    Several commands hand these out and they are finished differently, which is what `purpose` is
    for: `/link` is done the moment the link is followed, and `/unregister` destroys a binding
    and everything mirrored under it, so it waits to be run again where there is somebody to
    report the answer to. A board link can also carry the board somebody chose, for the same
    reason the purpose is here: the callback has nothing else to read it from. Rows here outlive
    the unbinding they authorised: this table is keyed by guild, not by repository. The callbacks
    are unauthenticated, and since #201's review `state` only names the row: what makes them safe is
    `bound_browser`, the browser Discord said is held by the member the link was issued for, which
    `consume` matches. Consumed by an UPDATE filtering on `consumed_at IS NULL`, so two clicks race
    in the database.
    """

    __tablename__ = "identity_verifications"
    __table_args__ = (
        UniqueConstraint("state", name="uq_identity_verifications_state"),
        # The pruner looks for the slice past the expiry without reading the rest.
        Index("ix_identity_verifications_expires_at", "expires_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(64), nullable=False)
    discord_guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    discord_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Which command handed this out, because the callback cannot tell and has to answer the
    # browser with a next step. No Python-side default: both callers name a purpose, and a
    # default here would be a way for a third one to forget. The server default exists for the
    # ALTER and for a process still running the old code, not so that anything reads it.
    purpose: Mapped[VerificationPurpose] = mapped_column(
        varchar_enum(VerificationPurpose, "verification_purpose"),
        nullable=False,
        server_default=text("'LINK'"),
    )
    # The board a board link was handed out to link, so that following it can link as well as
    # authorise. Issue #201. On the row and never in the URL: the state stays the only thing in
    # the link, and nobody can edit the board on its way to GitHub and back. Null means authorise
    # only, which every other purpose is and every row written before the column was. The owner
    # is null where nobody named one, as `Repository.project_owner` is.
    board_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    board_owner: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Whose board a bare number meant when the link was handed out: the repository's owner then.
    # Found reviewing #201. A bare number is "this repository's own owner's", worked out when the
    # link is followed - and a repository transferred in between made it the NEW owner's board of
    # that number. Null where an owner was named, which means the same thing whenever it is read.
    board_chosen_under: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The browser that proved, through Discord, that it is held by the member this link was issued
    # for - as a keyed hash of a cookie only that browser holds, never the cookie itself. Null until
    # then, and `consume` matches nothing that is null, so a link nobody has proved cannot be spent
    # by anybody: holding the state alone completes nothing. Found reviewing #201: a forwarded link
    # signed its issuer in as whoever clicked it.
    bound_browser: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The tiers the command that handed this link out was gated on, as `CommandRole` values joined
    # with commas: written by `/board link` and `/board authorise`, and null for every identity
    # link. Found reviewing #201. Following a board link keeps a credential that acts as the
    # member, and for `/board link` points the server at a board, up to ten minutes after the
    # command checked the role - so the callback asks Discord again, for exactly these. Text rather
    # than an enum column, because this layer sits below the one that names the tiers.
    tier: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class VerifiedIdentity(TimestampMixin, Base):
    """Who a Discord account last proved they are on GitHub here, and when they proved it.

    Kept rather than re-proved on every command, because the proof costs a browser visit, and the
    freshness rule lives with the service rather than here. One row per member and server, so
    every round trip replaces the one before, whatever it was for. Its own table for the reason
    `muted_members` is: `UserLinkStore.link` replaces the `user_links` row whenever the linked
    login changes.
    """

    __tablename__ = "verified_identities"
    __table_args__ = (
        UniqueConstraint(
            "discord_guild_id",
            "discord_user_id",
            name="uq_verified_identities_guild_discord",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    discord_guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    discord_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    github_login: Mapped[str] = mapped_column(String(255), nullable=False)
    # Not nullable here, unlike the installation above: this row only ever comes from
    # `GET /user` answering about the account that just authorised, which always carries an id.
    github_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Whether this proof came back through a link Discord bound to the member's own browser, which
    # every proof written since `0033` did and none before can be shown to have. Issue #94: a proof
    # that may let somebody in has to be theirs, and a forwarded link before `0033` signed in
    # whoever clicked it. False for every row from before `0039`, and read only by what grants.
    through_discord: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )


class LoggedConversation(TimestampMixin, Base):
    """One Discord thread whose messages are being published to its GitHub item.

    A row is kept after it stops, so who turned logging on and when stays on record.
    `discord_thread_id` records which thread was armed, because a rebuild or a relocation can
    replace the item's own pointer, and the conversation would otherwise go on capturing in a
    thread the item no longer points at.
    """

    __tablename__ = "logged_conversations"
    __table_args__ = (
        # Partial, so the rule is one open conversation per item rather than one ever.
        Index(
            "uq_logged_conversations_open_item",
            "tracked_item_id",
            unique=True,
            postgresql_where=text("stopped_at IS NULL"),
        ),
        # Read once per captured message, on a table that only grows. Partial for the same
        # reason as the one above: both queries that search by thread ask for an open one.
        Index(
            "ix_logged_conversations_open_thread",
            "discord_thread_id",
            postgresql_where=text("stopped_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tracked_item_id: Mapped[int] = mapped_column(
        ForeignKey("tracked_items.id", ondelete="CASCADE"), nullable=False
    )
    discord_thread_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Which channel that thread is in, which a relocation does not change: it moves the item to a
    # new thread and leaves this one where it was. The item row cannot answer it after that, so a
    # deleted channel stops the conversations whose thread was in it by this. Issue #306. Null
    # means not known yet. Discord is asked each time the bot connects, and when a channel is
    # deleted, but only about a conversation that is open or still holds messages.
    discord_channel_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    started_by_discord_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Null means it is still running.
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stopped_by_discord_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # The batch in flight, and how far along the message rows it reaches. Held here so that one
    # flush at a time per conversation is a property of the schema rather than a rule somebody
    # keeps. A claim older than the retry window belongs to a process that died holding it.
    flush_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    flush_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    flush_through_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Consecutive failures, to bound a conversation GitHub will never accept. Reset by a flush
    # that lands.
    failed_flushes: Mapped[int] = mapped_column(nullable=False, server_default=text("0"), default=0)


class LoggedMessage(TimestampMixin, Base):
    """One captured Discord message, waiting to be published.

    Deleted once the comment carrying it lands: these rows hold what people said. Buffered in a
    table rather than in memory because GitHub can be down, and an in-memory buffer facing a
    failed write either grows without bound or drops part of a conversation silently.
    """

    __tablename__ = "logged_messages"
    __table_args__ = (
        # Capture is idempotent on this, and its index leads with `conversation_id`, which the
        # flush's ordered read and the delete that follows also use.
        UniqueConstraint(
            "conversation_id", "discord_message_id", name="uq_logged_messages_conversation_message"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("logged_conversations.id", ondelete="CASCADE"), nullable=False
    )
    discord_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    discord_author_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    author_display_name: Mapped[str] = mapped_column(String(DISPLAY_NAME_WIDTH), nullable=False)
    content: Mapped[str] = mapped_column(String(TRANSCRIPT_LINE_WIDTH), nullable=False)
    # Who this message tagged, by Discord id, with the name each had when it was said. The
    # content carries `<@123>` and this says who 123 is; without it the flush could name a
    # linked person and nobody else. JSON has no integer keys, so the ids are decimal strings.
    mentions: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    # Discord's clock rather than ours. The rendered line is stamped with it and the quiet gap is
    # measured against it, so a flush held up by an outage does not read as a thread that went
    # quiet and publish the moment the outage ends.
    said_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Reminder(TimestampMixin, Base):
    """One ping somebody asked for, waiting for its time to come. Issue #229.

    A row rather than a task sleeping in memory, because the request has to outlive the process
    that was asked it: a reminder can be a year away, and a deploy, a crash or a restart in between
    would otherwise lose every one set before it, with nothing to say so.

    Deleted once it has gone out, or been given up on, so the table is the queue and nothing else:
    what is in it is what is still owed. `logged_messages` is emptied the same way and for the same
    reason - a row that has done its job is only a copy of somebody's words.

    The claim is a lease. `claimed_at` says when a sender took the reminder, and one older than the
    retry window belongs to a sender that stopped before finishing it. So a reminder goes out at
    least once rather than at most once: a process dying between Discord taking the post and the
    row being deleted sends it again, which is visible and harmless, where a lost reminder is
    neither.

    No foreign keys. The server, the channel and both people are Discord's, and nothing here owns
    them.
    """

    __tablename__ = "reminders"
    __table_args__ = (
        # The sender's one question, asked every tick: what is due, earliest first.
        Index("ix_reminders_due_at", "due_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    discord_guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Where /remind was run, which is where it goes off: a channel, or a thread in one.
    discord_channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Who is rung.
    discord_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Who asked for it: the same person, for a reminder somebody set for themselves.
    set_by_discord_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Null for a reminder set with nothing to say.
    message: Mapped[str | None] = mapped_column(String(REMINDER_MESSAGE_WIDTH), nullable=True)
    # The application's clock rather than the database's, as `LoggedConversation.started_at` is,
    # so a test can move it.
    set_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The send in flight. Null while nothing holds it.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Sends Discord would not take, to bound one it never will.
    failed_attempts: Mapped[int] = mapped_column(
        nullable=False, server_default=text("0"), default=0
    )
