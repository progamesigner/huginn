import sqlalchemy as sa
from alembic import op

from lib.database import GUID, Timestamp

revision = '4f70a3ec6871'
down_revision = '5fc9bdf10ec7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'trigger_deliveries',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('trigger_name', sa.Text(), nullable=False),
        sa.Column('delivery', GUID(), nullable=False),
        sa.Column('digest', sa.Text(), nullable=False),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('channel', sa.Text(), nullable=False),
        sa.Column('chat', sa.Text(), nullable=False),
        sa.Column('session_mode', sa.Text(), nullable=False, server_default='shared'),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('answer', sa.Text(), nullable=True),
        sa.Column('due', Timestamp(), nullable=True),
        sa.Column('failures', sa.Integer(), nullable=False, server_default='0'),
        sa.PrimaryKeyConstraint('id', name='pk_trigger_deliveries'),
        sa.UniqueConstraint(
            'trigger_name',
            'delivery',
            name='uq_trigger_deliveries_name_delivery',
        ),
        schema='public',
    )
    op.create_index(
        'ix_trigger_deliveries_due',
        'trigger_deliveries',
        ['due'],
        schema='public',
    )


def downgrade() -> None:
    op.drop_table('trigger_deliveries', schema='public')
