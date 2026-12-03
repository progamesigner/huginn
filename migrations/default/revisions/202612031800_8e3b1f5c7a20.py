import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from lib.database import GUID, Json, Timestamp

SCHEMA = 'public'

revision = '8e3b1f5c7a20'
down_revision = '61a0cb94de32'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'jobs',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('executors', postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            'payload',
            Json(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            'priority',
            sa.Integer(),
            server_default=sa.text('0'),
            nullable=False,
        ),
        sa.Column('timeout_s', sa.Integer(), nullable=False),
        sa.Column(
            'status',
            sa.Text(),
            server_default=sa.text("'queued'"),
            nullable=False,
        ),
        sa.Column('attempt', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('max_attempts', sa.Integer(), nullable=False),
        sa.Column(
            'not_before',
            Timestamp(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column('idempotency_key', sa.Text(), nullable=True),
        sa.Column('claimed_by', sa.Text(), nullable=True),
        sa.Column('lease_until', Timestamp(), nullable=True),
        sa.Column('token_hash', sa.Text(), nullable=True),
        sa.Column('origin_channel', sa.Text(), nullable=True),
        sa.Column('origin_chat', sa.Text(), nullable=True),
        sa.Column('result', Json(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            'updated_at',
            Timestamp(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column('finished_at', Timestamp(), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name='ck_jobs_status_known',
        ),
        sa.PrimaryKeyConstraint('id', name='pk_jobs'),
        sa.UniqueConstraint('idempotency_key', name='uq_jobs_idempotency_key'),
        schema=SCHEMA,
    )
    op.create_index(
        'ix_jobs_status_not_before',
        'jobs',
        ['status', 'not_before'],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table('jobs', schema=SCHEMA)
