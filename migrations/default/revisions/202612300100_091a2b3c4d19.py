"""Store decision trigger results."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '091a2b3c4d19'
down_revision = 'f8091a2b3c18'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'trigger_decision',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('trigger_name', sa.Text(), nullable=False),
        sa.Column('idempotency_key', sa.Text(), nullable=False),
        sa.Column('correlation', postgresql.JSONB(), nullable=False),
        sa.Column('choice', sa.Text(), nullable=False),
        sa.Column('confidence', sa.Float(), nullable=True),
        sa.Column('probabilities', postgresql.JSONB(), nullable=False),
        sa.Column('model', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_trigger_decision'),
        sa.UniqueConstraint(
            'trigger_name',
            'idempotency_key',
            name='uq_trigger_decision_trigger_name',
        ),
        schema='public',
    )


def downgrade() -> None:
    op.drop_table('trigger_decision', schema='public')
