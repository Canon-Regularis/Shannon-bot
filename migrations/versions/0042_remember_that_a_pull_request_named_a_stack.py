"""Remember that a pull request's payload named a GitHub stack

Issue #289, second part. Pull requests stacked by hand are found by their branches: one that
targets another's branch stands on it. The layers of a stack GitHub keeps target each other's
branches just the same, and this bot can know their branches before it has placed them in the
stack, from a label or a `/refresh`. Without this, such a stack would be shown as a chain until
each layer had a delivery of its own that reads the stack.

Nothing is filled. A row from before is in a chain or not by its branches and its stack alone until
its next delivery says.

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-27

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tracked_items", sa.Column("pr_names_stack", sa.Boolean(), nullable=True))


def downgrade() -> None:
    """Nothing before this reads the column, and each pull request's next delivery teaches it again.

    The places of chains made by hand are cleared with it. The build before this writes none, but
    it draws any place it finds as a GitHub stack's, and would show the chain from #7 as stack #7
    for as long as it runs. After an upgrade, the next lifecycle delivery works them out from the
    open pull requests, as if they were new: a layer already merged or closed is not put back.
    """
    op.execute(
        "UPDATE tracked_items SET stack_number = NULL, stack_position = NULL, stack_size = NULL, "
        "stack_native = NULL, stack_listed = true, stack_thread_seen = NULL, "
        "stack_revision = stack_revision + 1 WHERE stack_native IS FALSE"
    )
    op.drop_column("tracked_items", "pr_names_stack")
