"""Keep why a runner's attempt failed."""

import sqlalchemy as sa
from alembic import op

revision = '7a8b9c0d1e26'
down_revision = '6f7a8b9c0d25'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agent_run_attempt',
        sa.Column('reason', sa.Text(), nullable=True),
        schema='public',
    )


def downgrade() -> None:
    op.drop_column('agent_run_attempt', 'reason', schema='public')
