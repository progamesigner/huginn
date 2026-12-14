import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = 'b8c9d0e1f208'
down_revision = 'a7b8c9d0e107'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'message_owner',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('api_key', sa.Text(), nullable=False),
        sa.Column('channel', sa.Text(), nullable=False),
        sa.Column('chat', sa.Text(), nullable=False),
        sa.Column('external_message_id', sa.Text(), nullable=False),
        sa.Column('interaction_id', sa.UUID(), nullable=True),
        sa.Column('interaction_ids', postgresql.ARRAY(sa.UUID()), nullable=False),
        sa.Column('content', postgresql.JSONB(), nullable=False),
        sa.Column('deleted', sa.Boolean(), nullable=False),
        sa.Column('closed_label', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='pk_message_owner'),
        schema='public',
    )
    op.create_index(
        'ix_message_owner_interaction',
        'message_owner',
        ['interaction_id'],
        unique=True,
        schema='public',
    )

    for name in ('api_key', 'created_at'):
        op.create_index(
            f'ix_message_owner_{name}',
            'message_owner',
            [name],
            schema='public',
        )


def downgrade() -> None:
    op.drop_table('message_owner', schema='public')
