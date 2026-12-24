"""Keep when each person wants the daily list of what waits for them."""

import sqlalchemy as sa
from alembic import op

revision = 'a3b4c5d6e713'
down_revision = 'f2a3b4c5d612'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'task_digest',
        sa.Column('account_id', sa.UUID(), nullable=False),
        sa.Column('at', sa.Text(), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "at ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'",
            name='ck_task_digest_at_is_a_time',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_task_digest_account_id_identity_account',
            ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('account_id', name='pk_task_digest'),
        schema='public',
    )


def downgrade() -> None:
    op.drop_table('task_digest', schema='public')
