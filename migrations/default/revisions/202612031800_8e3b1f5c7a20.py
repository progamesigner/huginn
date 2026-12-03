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
        sa.Column('expires_at', Timestamp(), nullable=True),
        sa.Column('idempotency_key', sa.Text(), nullable=True),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('origin_channel', sa.Text(), nullable=True),
        sa.Column('origin_chat', sa.Text(), nullable=True),
        sa.Column(
            'notify',
            sa.Text(),
            server_default=sa.text("'failure'"),
            nullable=False,
        ),
        sa.Column('output', Json(), nullable=True),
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
        sa.CheckConstraint(
            "notify IN ('none', 'failure', 'finish')",
            name='ck_jobs_notify_known',
        ),
        sa.PrimaryKeyConstraint('id', name='pk_jobs'),
        sa.UniqueConstraint(
            'created_by',
            'idempotency_key',
            name='uq_jobs_created_by',
        ),
        schema=SCHEMA,
    )
    op.create_index(
        'ix_jobs_status_not_before',
        'jobs',
        ['status', 'not_before'],
        schema=SCHEMA,
    )
    op.create_index(
        'ix_jobs_origin',
        'jobs',
        ['origin_channel', 'origin_chat'],
        schema=SCHEMA,
    )
    op.create_table(
        'job_attempts',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('job_id', GUID(), nullable=False),
        sa.Column('number', sa.Integer(), nullable=False),
        sa.Column('runner', sa.Text(), nullable=False),
        sa.Column('executor', sa.Text(), nullable=False),
        sa.Column(
            'status',
            sa.Text(),
            server_default=sa.text("'running'"),
            nullable=False,
        ),
        sa.Column('token_hash', sa.Text(), nullable=True),
        sa.Column('lease_until', Timestamp(), nullable=False),
        sa.Column('deadline', Timestamp(), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column(
            'started_at',
            Timestamp(),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column('finished_at', Timestamp(), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'lost', 'timed_out')",
            name='ck_job_attempts_status_known',
        ),
        sa.ForeignKeyConstraint(
            ['job_id'],
            [f'{SCHEMA}.jobs.id'],
            name='fk_job_attempts_job_id_jobs',
            ondelete='CASCADE',
        ),
        sa.PrimaryKeyConstraint('id', name='pk_job_attempts'),
        sa.UniqueConstraint('token_hash', name='uq_job_attempts_token_hash'),
        schema=SCHEMA,
    )
    op.create_index(
        'ix_job_attempts_job_id',
        'job_attempts',
        ['job_id'],
        schema=SCHEMA,
    )
    op.create_index(
        'ix_job_attempts_status_lease_until',
        'job_attempts',
        ['status', 'lease_until'],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table('job_attempts', schema=SCHEMA)
    op.drop_table('jobs', schema=SCHEMA)
