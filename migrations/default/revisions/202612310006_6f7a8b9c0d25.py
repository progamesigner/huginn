"""Drop the push marker that only v0.22.0 and older read."""

import sqlalchemy as sa
from alembic import op

revision = '6f7a8b9c0d25'
down_revision = '5e6f7a8b9c24'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column('message_push', 'outbox_migration', schema='public')


def downgrade() -> None:
    op.add_column(
        'message_push',
        sa.Column('outbox_migration', sa.Text(), nullable=True),
        schema='public',
    )
