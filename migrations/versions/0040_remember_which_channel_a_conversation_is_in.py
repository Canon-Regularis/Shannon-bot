"""Remember which channel a conversation is in

Issue #306. A deleted channel stopped the conversations logged in it by item: the pointer sweep
answers with the items whose thread was in the channel, and every conversation of those items was
stopped and emptied. A relocation breaks that. `/set_channel` moves an item to a new thread in
another channel and leaves its open conversation on the old one, so after a move the item row says
where the NEW thread is and nothing says where the conversation is.

That went wrong both ways. Deleting the channel the item moved OUT of stopped nothing, and the
conversation stayed armed against a dead thread, with the flusher still publishing words that were
deleted with the channel. Deleting the channel it moved INTO stopped the conversation in the old
thread, which still stands, and dropped what it was holding without telling it.

So the conversation records the channel of its own thread. A thread's channel is fixed when it is
created, so the value never needs changing once it is known.

Filled here only where the item still points at the conversation's thread, because only there does
the item's channel describe that thread. The rest are conversations whose item has since moved on
or been rebuilt, or whose item never recorded a channel, and the item cannot speak for them. They
stay null until Discord is asked where their thread is, which the bot does each time it connects
and when a channel is deleted. The answer is written down, or a thread that has gone is let go of.
Only a conversation that is open or still holds messages is asked about; one stopped and published
can publish nothing more, so it stays null for good.

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-24

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "logged_conversations", sa.Column("discord_channel_id", sa.BigInteger(), nullable=True)
    )
    op.execute(
        """
        UPDATE logged_conversations AS c
        SET discord_channel_id = t.discord_channel_id
        FROM tracked_items AS t
        WHERE t.id = c.tracked_item_id AND t.discord_thread_id = c.discord_thread_id
        """
    )


def downgrade() -> None:
    """A channel deletion goes back to stopping conversations by item, which is all the code
    before this asked of one, so dropping the column loses nothing it reads."""
    op.drop_column("logged_conversations", "discord_channel_id")
