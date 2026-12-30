"""Keep HTTP group membership separate from private chat namespaces."""

import sqlalchemy as sa
from alembic import op

revision = 'd6e7f8091a16'
down_revision = 'c5d6e7f80915'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'http_group_member',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column(
            'conversation_id',
            sa.Uuid(),
            sa.ForeignKey(
                'conversation.id',
                name='fk_http_group_member_conversation_id_conversation',
                ondelete='CASCADE',
            ),
            nullable=False,
        ),
        sa.Column('member', sa.Text(), nullable=False),
        sa.Column('owner', sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_http_group_member'),
        sa.UniqueConstraint(
            'conversation_id',
            'member',
            name='uq_http_group_member_conversation_id',
        ),
    )


def downgrade() -> None:
    op.drop_table('http_group_member')
