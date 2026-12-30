"""Keep Telegram group enrollment and command history per chat."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = 'f8091a2b3c18'
down_revision = 'e7f8091a2b17'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'telegram_room',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('chat', sa.Text(), nullable=False),
        sa.Column('primary_channel', sa.Text(), nullable=True),
        sa.Column('active', sa.ARRAY(sa.Text()), nullable=False),
        sa.Column('verified', postgresql.JSONB(), nullable=False),
        sa.Column('joined_at_event', postgresql.JSONB(), nullable=False),
        sa.Column('last_event', postgresql.JSONB(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_telegram_room'),
        sa.UniqueConstraint('chat', name='uq_telegram_room_chat'),
    )


def downgrade() -> None:
    op.drop_table('telegram_room')
