"""Keep each item's deliveries in order

Issue #215. Two workers never lease one delivery, but they could each lease one of the same pull
request, and finish them the wrong way round: a comment handled before the item it is on is there
is dropped for good. So a delivery now says what it is about, and the lease leaves alone whatever
another worker holds a delivery about.

Nothing is filled. A delivery stored before this says nothing and is leased as it was before.

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-30

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("webhook_events", sa.Column("subject", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("webhook_events", "subject")
