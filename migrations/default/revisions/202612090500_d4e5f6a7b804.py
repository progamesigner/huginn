import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from lib.database import GUID, Json, Timestamp

revision = 'd4e5f6a7b804'
down_revision = 'c3d4e5f6a703'
branch_labels = None
depends_on = None

_EMPTY_JSON = sa.text("'{}'::jsonb")


def upgrade() -> None:
    op.add_column(
        'trigger_schedule',
        sa.Column(
            'kind',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'turn'"),
        ),
        schema='public',
    )
    op.add_column(
        'trigger_schedule',
        sa.Column('origin_scope', Json(), nullable=True),
        schema='public',
    )

    op.alter_column(
        'agent_run',
        'conversation_id',
        existing_type=GUID(),
        nullable=True,
        schema='public',
    )
    op.add_column(
        'agent_run',
        sa.Column('origin_scope', Json(), nullable=True),
        schema='public',
    )
    op.drop_constraint(
        'ck_agent_run_kind_known',
        'agent_run',
        schema='public',
        type_='check',
    )
    op.create_check_constraint(
        'ck_agent_run_kind_non_empty',
        'agent_run',
        'length(btrim(kind)) > 0',
        schema='public',
    )

    op.drop_constraint(
        'ck_agent_run_attempt_status_known',
        'agent_run_attempt',
        schema='public',
        type_='check',
    )
    op.create_check_constraint(
        'ck_agent_run_attempt_status_known',
        'agent_run_attempt',
        "status IN ('cancelled', 'failed', 'lost', 'running', 'succeeded', "
        "'timed_out', 'waiting_for_input')",
        schema='public',
    )

    op.drop_table('trigger_deliveries', schema='public')
    op.drop_table('job_schedules', schema='public')
    op.drop_table('job_attempts', schema='public')
    op.drop_table('jobs', schema='public')


def downgrade() -> None:
    op.create_table(
        'jobs',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('executors', postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column('payload', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column(
            'priority',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('0'),
        ),
        sa.Column('timeout_s', sa.Integer(), nullable=False),
        sa.Column(
            'status',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'queued'"),
        ),
        sa.Column('attempt', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('max_attempts', sa.Integer(), nullable=False),
        sa.Column(
            'not_before',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('expires_at', Timestamp(), nullable=True),
        sa.Column('idempotency_key', sa.Text(), nullable=True),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('origin_channel', sa.Text(), nullable=True),
        sa.Column('origin_chat', sa.Text(), nullable=True),
        sa.Column('origin_scope', Json(), nullable=True),
        sa.Column(
            'notify',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'failure'"),
        ),
        sa.Column('output', Json(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            'updated_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('finished_at', Timestamp(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='pk_jobs'),
        sa.UniqueConstraint('created_by', 'idempotency_key', name='uq_jobs_created_by'),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
            name='ck_jobs_status_known',
        ),
        sa.CheckConstraint(
            "notify IN ('none', 'failure', 'finish')",
            name='ck_jobs_notify_known',
        ),
        schema='public',
    )
    op.create_index(
        'ix_jobs_status_not_before',
        'jobs',
        ['status', 'not_before'],
        schema='public',
    )
    op.create_index(
        'ix_jobs_origin',
        'jobs',
        ['origin_channel', 'origin_chat'],
        schema='public',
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
            nullable=False,
            server_default=sa.text("'running'"),
        ),
        sa.Column('token_hash', sa.Text(), nullable=True),
        sa.Column('lease_until', Timestamp(), nullable=False),
        sa.Column('deadline', Timestamp(), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column(
            'started_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('finished_at', Timestamp(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='pk_job_attempts'),
        sa.ForeignKeyConstraint(
            ['job_id'],
            ['public.jobs.id'],
            name='fk_job_attempts_job_id_jobs',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint('token_hash', name='uq_job_attempts_token_hash'),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'lost', 'timed_out')",
            name='ck_job_attempts_status_known',
        ),
        schema='public',
    )
    op.create_index(
        'ix_job_attempts_job_id',
        'job_attempts',
        ['job_id'],
        schema='public',
    )
    op.create_index(
        'ix_job_attempts_status_lease_until',
        'job_attempts',
        ['status', 'lease_until'],
        schema='public',
    )

    op.create_table(
        'job_schedules',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('creator', sa.Text(), nullable=False),
        sa.Column('channel', sa.Text(), nullable=False),
        sa.Column('chat', sa.Text(), nullable=False),
        sa.Column('cron', sa.Text(), nullable=False),
        sa.Column('timezone', sa.Text(), nullable=False),
        sa.Column('next_run', Timestamp(), nullable=False),
        sa.Column('executor', sa.Text(), nullable=True),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('origin_scope', Json(), nullable=True),
        sa.Column('timeout_s', sa.Integer(), nullable=False),
        sa.Column('max_attempts', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_job_schedules'),
        schema='public',
    )
    op.create_index(
        'ix_job_schedules_origin',
        'job_schedules',
        ['channel', 'chat'],
        schema='public',
    )
    op.create_index(
        'ix_job_schedules_next_run',
        'job_schedules',
        ['next_run'],
        schema='public',
    )

    op.create_table(
        'trigger_deliveries',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('trigger_name', sa.Text(), nullable=False),
        sa.Column('delivery', GUID(), nullable=False),
        sa.Column('digest', sa.Text(), nullable=False),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('channel', sa.Text(), nullable=False),
        sa.Column('chat', sa.Text(), nullable=False),
        sa.Column(
            'session_mode',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'shared'"),
        ),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('answer', sa.Text(), nullable=True),
        sa.Column('due', Timestamp(), nullable=True),
        sa.Column(
            'failures',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('0'),
        ),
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

    op.drop_constraint(
        'ck_agent_run_attempt_status_known',
        'agent_run_attempt',
        schema='public',
        type_='check',
    )
    op.create_check_constraint(
        'ck_agent_run_attempt_status_known',
        'agent_run_attempt',
        "status IN ('cancelled', 'failed', 'lost', 'running', 'succeeded', "
        "'waiting_for_input')",
        schema='public',
    )

    op.drop_constraint(
        'ck_agent_run_kind_non_empty',
        'agent_run',
        schema='public',
        type_='check',
    )
    op.create_check_constraint(
        'ck_agent_run_kind_known',
        'agent_run',
        "kind IN ('background', 'subagent', 'turn')",
        schema='public',
    )
    op.drop_column('agent_run', 'origin_scope', schema='public')
    op.alter_column(
        'agent_run',
        'conversation_id',
        existing_type=GUID(),
        nullable=False,
        schema='public',
    )

    op.drop_column('trigger_schedule', 'origin_scope', schema='public')
    op.drop_column('trigger_schedule', 'kind', schema='public')
