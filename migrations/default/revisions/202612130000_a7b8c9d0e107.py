import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = 'a7b8c9d0e107'
down_revision = 'f6a7b8c9d006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'message_push',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('api_key', sa.Text(), nullable=False),
        sa.Column('idempotency_key', sa.Text(), nullable=False),
        sa.Column('request_hash', sa.Text(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('receipt', postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'sent')",
            name='ck_message_push_status',
        ),
        sa.CheckConstraint(
            "(status = 'sent') = (receipt IS NOT NULL)",
            name='ck_message_push_receipt',
        ),
        sa.PrimaryKeyConstraint('id', name='pk_message_push'),
        schema='public',
    )
    op.create_index(
        'ix_message_push_key',
        'message_push',
        ['api_key', 'idempotency_key'],
        unique=True,
        schema='public',
    )
    op.create_index(
        'ix_message_push_updated_at',
        'message_push',
        ['updated_at'],
        schema='public',
    )


def downgrade() -> None:
    op.drop_table('message_push', schema='public')
