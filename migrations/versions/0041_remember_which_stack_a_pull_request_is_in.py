"""Remember which stack a pull request is in

Issue #289. GitHub stacks pull requests: an ordered chain in one repository, each one's base the
head branch of the one below, landing from the bottom up. Nothing here knew. A merge into the
branch of the pull request below read as landed, a retarget was a silent redraw, and the layers'
threads never heard about each other.

A pull request's place in a stack is kept on its own row: the stack's number, its one-based
position with 1 at the bottom, the stack's size, and whether GitHub keeps the stack (False is
for a chain found by branch names, which the issue's second part adds). Columns rather than a
table of their own, because a pull request is in one stack at most and the block reads its place
on every sync.

Its base and head branches are kept beside them, because a pull request stacked on another targets
that one's branch: finding the layer above or below in a chain GitHub does not keep is a search by
branch name. This part only keeps them.

Three counters: one raised on every write to the place or redraw owed, the one the block last
showed, and one raised only when the place itself is written or forgotten, which a layer's own lines
are keyed on. A layer whose block shows an older one is owed a redraw, so a delivery cut short
before redrawing leaves the debt for the next one rather than losing it. And whether the other
layers' blocks list the layer: not once a list of the stack was read without it or the stack
answered 404, or, with no list to read, once another layer's own payload took its exact place, until
a list holds it again. And the thread the stack last saw each layer in: the other layers' blocks
link it, so a layer in a new thread makes them owed a redraw. And the newest delivery of the pull
request that reads its stack, by GitHub's update time and then the queue's number: only a payload
no newer one has overtaken is believed about leaving a stack. The row's own newest delivery is no
guide, because a label or a review request moves it too and never reads the stack.

Nothing is filled. GitHub is the only source for a stack. A pull request's branches are learned
from its next delivery, and its place from its own next `opened`, `reopened`, `edited`, `closed`,
`synchronize` or `stacked` delivery; until then every row reads as in no stack, which is what the
code before this said about all of them.

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-25

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0041"
down_revision: str | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tracked_items", sa.Column("pr_base_ref", sa.Text(), nullable=True))
    op.add_column("tracked_items", sa.Column("pr_head_ref", sa.Text(), nullable=True))
    op.add_column("tracked_items", sa.Column("stack_number", sa.Integer(), nullable=True))
    op.add_column("tracked_items", sa.Column("stack_position", sa.Integer(), nullable=True))
    op.add_column("tracked_items", sa.Column("stack_size", sa.Integer(), nullable=True))
    op.add_column("tracked_items", sa.Column("stack_native", sa.Boolean(), nullable=True))
    op.add_column(
        "tracked_items",
        sa.Column("stack_revision", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "tracked_items",
        sa.Column(
            "stack_shown_revision", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.add_column(
        "tracked_items",
        sa.Column(
            "stack_place_revision", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.add_column(
        "tracked_items",
        sa.Column("stack_listed", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column("tracked_items", sa.Column("stack_thread_seen", sa.BigInteger(), nullable=True))
    op.add_column(
        "tracked_items",
        sa.Column("stack_payload_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "tracked_items", sa.Column("stack_payload_delivery_id", sa.BigInteger(), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_tracked_items_stack_whole"),
        "tracked_items",
        "stack_number IS NULL OR ("
        "stack_position IS NOT NULL AND stack_size IS NOT NULL AND stack_native IS NOT NULL"
        " AND stack_position BETWEEN 1 AND stack_size)",
    )
    op.create_index(
        "ix_tracked_items_repo_head_ref", "tracked_items", ["repository_id", "pr_head_ref"]
    )
    op.create_index(
        "ix_tracked_items_repo_base_ref", "tracked_items", ["repository_id", "pr_base_ref"]
    )
    op.create_index(
        "ix_tracked_items_repo_stack", "tracked_items", ["repository_id", "stack_number"]
    )


def downgrade() -> None:
    """Nothing before this reads a pull request's branches or its stack, so dropping them loses
    nothing the older code asks for. What is lost is only what the next deliveries teach again."""
    op.drop_index("ix_tracked_items_repo_stack", table_name="tracked_items")
    op.drop_index("ix_tracked_items_repo_base_ref", table_name="tracked_items")
    op.drop_index("ix_tracked_items_repo_head_ref", table_name="tracked_items")
    op.drop_constraint(op.f("ck_tracked_items_stack_whole"), "tracked_items", type_="check")
    op.drop_column("tracked_items", "stack_payload_delivery_id")
    op.drop_column("tracked_items", "stack_payload_updated_at")
    op.drop_column("tracked_items", "stack_thread_seen")
    op.drop_column("tracked_items", "stack_listed")
    op.drop_column("tracked_items", "stack_place_revision")
    op.drop_column("tracked_items", "stack_shown_revision")
    op.drop_column("tracked_items", "stack_revision")
    op.drop_column("tracked_items", "stack_native")
    op.drop_column("tracked_items", "stack_size")
    op.drop_column("tracked_items", "stack_position")
    op.drop_column("tracked_items", "stack_number")
    op.drop_column("tracked_items", "pr_head_ref")
    op.drop_column("tracked_items", "pr_base_ref")
