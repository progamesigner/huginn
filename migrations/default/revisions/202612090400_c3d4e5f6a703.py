import sqlalchemy as sa
from alembic import op

from lib.database import GUID, Json, Timestamp

revision = 'c3d4e5f6a703'
down_revision = 'b2c3d4e5f602'
branch_labels = None
depends_on = None

_EMPTY_JSON = sa.text("'{}'::jsonb")


def upgrade() -> None:
    op.create_table(
        'trigger_schedule',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('mode', sa.Text(), nullable=False, server_default=sa.text("'cron'")),
        sa.Column('cron', sa.Text(), nullable=True),
        sa.Column('run_at_local', sa.DateTime(timezone=False), nullable=True),
        sa.Column('time_zone', sa.Text(), nullable=False),
        sa.Column('next_run_at', Timestamp(), nullable=True),
        sa.Column('max_runs', sa.Integer(), nullable=True),
        sa.Column(
            'run_count',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('0'),
        ),
        sa.Column(
            'status',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('executor', sa.Text(), nullable=True),
        sa.Column('timeout_s', sa.Integer(), nullable=False),
        sa.Column('max_attempts', sa.Integer(), nullable=False),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_trigger_schedule'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversation.id'],
            name='fk_trigger_schedule_conversation_id_conversation',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_trigger_schedule_account_id_identity_account',
            ondelete='SET NULL',
        ),
        sa.CheckConstraint(
            "mode IN ('cron', 'once')",
            name='ck_trigger_schedule_mode_known',
        ),
        sa.CheckConstraint(
            "status IN ('active', 'cancelled', 'completed', 'paused')",
            name='ck_trigger_schedule_status_known',
        ),
        sa.CheckConstraint(
            "(mode = 'cron' AND cron IS NOT NULL AND run_at_local IS NULL) OR "
            "(mode = 'once' AND run_at_local IS NOT NULL AND cron IS NULL)",
            name='ck_trigger_schedule_mode_fields',
        ),
        sa.CheckConstraint(
            'max_runs IS NULL OR run_count <= max_runs',
            name='ck_trigger_schedule_run_count_bounds',
        ),
        schema='public',
    )
    op.create_index(
        'ix_trigger_schedule_conversation_id',
        'trigger_schedule',
        ['conversation_id'],
        schema='public',
    )
    op.create_index(
        'ix_trigger_schedule_next_run_at',
        'trigger_schedule',
        ['next_run_at'],
        postgresql_where=sa.text("status = 'active' AND next_run_at IS NOT NULL"),
        schema='public',
    )

    op.create_table(
        'trigger_webhook',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('secret_token_hash', sa.LargeBinary(), nullable=False),
        sa.Column(
            'session_mode',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'shared'"),
        ),
        sa.Column(
            'status',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
        sa.Column(
            'rate_limit_per_min',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('30'),
        ),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_trigger_webhook'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversation.id'],
            name='fk_trigger_webhook_conversation_id_conversation',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_trigger_webhook_account_id_identity_account',
            ondelete='SET NULL',
        ),
        sa.UniqueConstraint(
            'secret_token_hash',
            name='uq_trigger_webhook_secret_token_hash',
        ),
        sa.CheckConstraint(
            "session_mode IN ('isolated', 'shared')",
            name='ck_trigger_webhook_session_mode_known',
        ),
        sa.CheckConstraint(
            "status IN ('active', 'disabled')",
            name='ck_trigger_webhook_status_known',
        ),
        sa.CheckConstraint(
            'rate_limit_per_min > 0',
            name='ck_trigger_webhook_rate_limit_positive',
        ),
        schema='public',
    )
    op.create_index(
        'ix_trigger_webhook_conversation_id',
        'trigger_webhook',
        ['conversation_id'],
        schema='public',
    )

    op.create_table(
        'agent_run',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('runtime_kind', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column(
            'session_mode',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'shared'"),
        ),
        sa.Column(
            'status',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'queued'"),
        ),
        sa.Column(
            'priority',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('0'),
        ),
        sa.Column('depth', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('workspace_key', sa.Text(), nullable=False),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('payload', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column(
            'notify_policy',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'failure'"),
        ),
        sa.Column('timeout_s', sa.Integer(), nullable=False),
        sa.Column(
            'attempt_count',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('0'),
        ),
        sa.Column(
            'max_attempts',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('1'),
        ),
        sa.Column(
            'not_before_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('expires_at', Timestamp(), nullable=True),
        sa.Column('idempotency_key', sa.Text(), nullable=True),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('parent_run_id', GUID(), nullable=True),
        sa.Column('schedule_id', GUID(), nullable=True),
        sa.Column('webhook_id', GUID(), nullable=True),
        sa.Column('callback_id', GUID(), nullable=True),
        sa.Column('interaction_id', GUID(), nullable=True),
        sa.Column('output', Json(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.Column('finished_at', Timestamp(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='pk_agent_run'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversation.id'],
            name='fk_agent_run_conversation_id_conversation',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_agent_run_account_id_identity_account',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['parent_run_id'],
            ['public.agent_run.id'],
            name='fk_agent_run_parent_run_id_agent_run',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['schedule_id'],
            ['public.trigger_schedule.id'],
            name='fk_agent_run_schedule_id_trigger_schedule',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['webhook_id'],
            ['public.trigger_webhook.id'],
            name='fk_agent_run_webhook_id_trigger_webhook',
            ondelete='SET NULL',
        ),
        sa.UniqueConstraint(
            'created_by',
            'idempotency_key',
            name='uq_agent_run_created_by',
        ),
        sa.CheckConstraint(
            "runtime_kind IN ('api', 'runner')",
            name='ck_agent_run_runtime_kind_known',
        ),
        sa.CheckConstraint(
            "kind IN ('background', 'subagent', 'turn')",
            name='ck_agent_run_kind_known',
        ),
        sa.CheckConstraint(
            "session_mode IN ('isolated', 'shared')",
            name='ck_agent_run_session_mode_known',
        ),
        sa.CheckConstraint(
            "status IN ('cancelled', 'expired', 'failed', 'queued', 'running', "
            "'succeeded', 'waiting_for_input')",
            name='ck_agent_run_status_known',
        ),
        sa.CheckConstraint(
            "notify_policy IN ('none', 'failure', 'finish')",
            name='ck_agent_run_notify_policy_known',
        ),
        sa.CheckConstraint(
            'depth >= 0 AND depth <= 5',
            name='ck_agent_run_depth_bounds',
        ),
        sa.CheckConstraint(
            'num_nonnulls(schedule_id, webhook_id, callback_id, interaction_id) <= 1',
            name='ck_agent_run_single_origin_source',
        ),
        schema='public',
    )
    op.create_index(
        'ix_agent_run_queued',
        'agent_run',
        ['priority', 'not_before_at', 'id'],
        postgresql_where=sa.text("status = 'queued'"),
        schema='public',
    )
    op.create_index(
        'ix_agent_run_conversation_created',
        'agent_run',
        ['conversation_id', 'created_at'],
        schema='public',
    )
    op.create_index(
        'ix_agent_run_parent_run_id',
        'agent_run',
        ['parent_run_id'],
        postgresql_where=sa.text('parent_run_id IS NOT NULL'),
        schema='public',
    )

    op.create_table(
        'trigger_callback',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('parent_run_id', GUID(), nullable=True),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('token_hash', sa.LargeBinary(), nullable=False),
        sa.Column('context', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column(
            'max_uses',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('1'),
        ),
        sa.Column(
            'use_count',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('0'),
        ),
        sa.Column('expires_at', Timestamp(), nullable=False),
        sa.Column('revoked_at', Timestamp(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_trigger_callback'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversation.id'],
            name='fk_trigger_callback_conversation_id_conversation',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_trigger_callback_account_id_identity_account',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['parent_run_id'],
            ['public.agent_run.id'],
            name='fk_trigger_callback_parent_run_id_agent_run',
            ondelete='SET NULL',
        ),
        sa.UniqueConstraint('token_hash', name='uq_trigger_callback_token_hash'),
        sa.CheckConstraint(
            'max_uses > 0 AND use_count >= 0 AND use_count <= max_uses',
            name='ck_trigger_callback_use_count_bounds',
        ),
        schema='public',
    )
    op.create_index(
        'ix_trigger_callback_conversation_id',
        'trigger_callback',
        ['conversation_id'],
        schema='public',
    )
    op.create_index(
        'ix_trigger_callback_expires_at',
        'trigger_callback',
        ['expires_at'],
        postgresql_where=sa.text('revoked_at IS NULL'),
        schema='public',
    )

    op.create_table(
        'interaction',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('agent_run_id', GUID(), nullable=True),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column(
            'status',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('options', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column('action_payload', Json(), nullable=True),
        sa.Column('payload_digest', sa.LargeBinary(), nullable=True),
        sa.Column('response', Json(), nullable=True),
        sa.Column('resolved_by_account_id', GUID(), nullable=True),
        sa.Column('expires_at', Timestamp(), nullable=False),
        sa.Column('resolved_at', Timestamp(), nullable=True),
        sa.Column('consumed_at', Timestamp(), nullable=True),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_interaction'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversation.id'],
            name='fk_interaction_conversation_id_conversation',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_interaction_account_id_identity_account',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['agent_run_id'],
            ['public.agent_run.id'],
            name='fk_interaction_agent_run_id_agent_run',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['resolved_by_account_id'],
            ['public.identity_account.id'],
            name='fk_interaction_resolved_by_account_id_identity_account',
            ondelete='RESTRICT',
        ),
        sa.CheckConstraint(
            "kind IN ('ask_user', 'options', 'propose_action')",
            name='ck_interaction_kind_known',
        ),
        sa.CheckConstraint(
            "status IN ('cancelled', 'consumed', 'expired', 'pending', 'resolved')",
            name='ck_interaction_status_known',
        ),
        sa.CheckConstraint(
            "kind != 'propose_action' OR payload_digest IS NOT NULL",
            name='ck_interaction_propose_requires_digest',
        ),
        schema='public',
    )
    op.create_index(
        'ix_interaction_pending_conversation',
        'interaction',
        ['conversation_id', 'created_at'],
        postgresql_where=sa.text("status = 'pending'"),
        schema='public',
    )
    op.create_index(
        'ix_interaction_agent_run_id',
        'interaction',
        ['agent_run_id'],
        postgresql_where=sa.text('agent_run_id IS NOT NULL'),
        schema='public',
    )

    op.create_table(
        'interaction_approval',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('interaction_id', GUID(), nullable=False),
        sa.Column('approver_account_id', GUID(), nullable=False),
        sa.Column('payload_digest', sa.LargeBinary(), nullable=False),
        sa.Column('token_hash', sa.LargeBinary(), nullable=False),
        sa.Column('expires_at', Timestamp(), nullable=False),
        sa.Column('consumed_at', Timestamp(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_interaction_approval'),
        sa.ForeignKeyConstraint(
            ['interaction_id'],
            ['public.interaction.id'],
            name='fk_interaction_approval_interaction_id_interaction',
            ondelete='RESTRICT',
        ),
        sa.ForeignKeyConstraint(
            ['approver_account_id'],
            ['public.identity_account.id'],
            name='fk_interaction_approval_approver_account_id_identity_account',
            ondelete='RESTRICT',
        ),
        sa.UniqueConstraint('token_hash', name='uq_interaction_approval_token_hash'),
        schema='public',
    )
    op.create_index(
        'ix_interaction_approval_interaction_id',
        'interaction_approval',
        ['interaction_id'],
        schema='public',
    )
    op.create_index(
        'ix_interaction_approval_approver_account_id',
        'interaction_approval',
        ['approver_account_id'],
        schema='public',
    )

    op.create_foreign_key(
        'fk_agent_run_callback_id_trigger_callback',
        'agent_run',
        'trigger_callback',
        ['callback_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )
    op.create_foreign_key(
        'fk_agent_run_interaction_id_interaction',
        'agent_run',
        'interaction',
        ['interaction_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )

    op.create_table(
        'agent_run_executor',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('agent_run_id', GUID(), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('executor', sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_agent_run_executor'),
        sa.ForeignKeyConstraint(
            ['agent_run_id'],
            ['public.agent_run.id'],
            name='fk_agent_run_executor_agent_run_id_agent_run',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint(
            'agent_run_id',
            'position',
            name='uq_agent_run_executor_agent_run_id',
        ),
        sa.UniqueConstraint(
            'agent_run_id',
            'executor',
            name='uq_agent_run_executor_agent_run_id_executor',
        ),
        schema='public',
    )
    op.create_index(
        'ix_agent_run_executor_executor_run',
        'agent_run_executor',
        ['executor', 'agent_run_id'],
        schema='public',
    )

    op.create_table(
        'agent_run_attempt',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('agent_run_id', GUID(), nullable=False),
        sa.Column('number', sa.Integer(), nullable=False),
        sa.Column('runner', sa.Text(), nullable=False),
        sa.Column('executor', sa.Text(), nullable=False),
        sa.Column(
            'status',
            sa.Text(),
            nullable=False,
            server_default=sa.text("'running'"),
        ),
        sa.Column('token_hash', sa.LargeBinary(), nullable=False),
        sa.Column('lease_until', Timestamp(), nullable=False),
        sa.Column('deadline_at', Timestamp(), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column(
            'started_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('finished_at', Timestamp(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='pk_agent_run_attempt'),
        sa.ForeignKeyConstraint(
            ['agent_run_id'],
            ['public.agent_run.id'],
            name='fk_agent_run_attempt_agent_run_id_agent_run',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint(
            'agent_run_id',
            'number',
            name='uq_agent_run_attempt_agent_run_id',
        ),
        sa.UniqueConstraint('token_hash', name='uq_agent_run_attempt_token_hash'),
        sa.CheckConstraint(
            "status IN ('cancelled', 'failed', 'lost', 'running', 'succeeded', "
            "'waiting_for_input')",
            name='ck_agent_run_attempt_status_known',
        ),
        schema='public',
    )
    op.create_index(
        'ix_agent_run_attempt_running_lease',
        'agent_run_attempt',
        ['lease_until'],
        postgresql_where=sa.text("status = 'running'"),
        schema='public',
    )

    op.create_table(
        'agent_run_steer',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('agent_run_id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('consumed_at', Timestamp(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_agent_run_steer'),
        sa.ForeignKeyConstraint(
            ['agent_run_id'],
            ['public.agent_run.id'],
            name='fk_agent_run_steer_agent_run_id_agent_run',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_agent_run_steer_account_id_identity_account',
            ondelete='SET NULL',
        ),
        schema='public',
    )
    op.create_index(
        'ix_agent_run_steer_pending',
        'agent_run_steer',
        ['agent_run_id', 'created_at'],
        postgresql_where=sa.text('consumed_at IS NULL'),
        schema='public',
    )

    # Wire cross-domain FKs onto conversation_turn and conversation_anchor.
    op.add_column(
        'conversation_turn',
        sa.Column('agent_run_id', GUID(), nullable=True),
        schema='public',
    )
    op.create_foreign_key(
        'fk_conversation_turn_agent_run_id_agent_run',
        'conversation_turn',
        'agent_run',
        ['agent_run_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )
    op.create_index(
        'ix_conversation_turn_agent_run_id',
        'conversation_turn',
        ['agent_run_id'],
        postgresql_where=sa.text('agent_run_id IS NOT NULL'),
        schema='public',
    )

    op.add_column(
        'conversation_anchor',
        sa.Column('agent_run_id', GUID(), nullable=True),
        schema='public',
    )
    op.add_column(
        'conversation_anchor',
        sa.Column('schedule_id', GUID(), nullable=True),
        schema='public',
    )
    op.add_column(
        'conversation_anchor',
        sa.Column('interaction_id', GUID(), nullable=True),
        schema='public',
    )
    op.create_foreign_key(
        'fk_conversation_anchor_agent_run_id_agent_run',
        'conversation_anchor',
        'agent_run',
        ['agent_run_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )
    op.create_foreign_key(
        'fk_conversation_anchor_schedule_id_trigger_schedule',
        'conversation_anchor',
        'trigger_schedule',
        ['schedule_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )
    op.create_foreign_key(
        'fk_conversation_anchor_interaction_id_interaction',
        'conversation_anchor',
        'interaction',
        ['interaction_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )
    op.create_check_constraint(
        'ck_conversation_anchor_single_anchor_target',
        'conversation_anchor',
        'num_nonnulls(turn_id, agent_run_id, schedule_id, interaction_id) <= 1',
        schema='public',
    )
    op.create_index(
        'ix_conversation_anchor_interaction_id',
        'conversation_anchor',
        ['interaction_id'],
        postgresql_where=sa.text('interaction_id IS NOT NULL'),
        schema='public',
    )


def downgrade() -> None:
    op.drop_index(
        'ix_conversation_anchor_interaction_id',
        table_name='conversation_anchor',
        schema='public',
    )
    op.drop_constraint(
        'ck_conversation_anchor_single_anchor_target',
        'conversation_anchor',
        schema='public',
        type_='check',
    )
    op.drop_constraint(
        'fk_conversation_anchor_interaction_id_interaction',
        'conversation_anchor',
        schema='public',
        type_='foreignkey',
    )
    op.drop_constraint(
        'fk_conversation_anchor_schedule_id_trigger_schedule',
        'conversation_anchor',
        schema='public',
        type_='foreignkey',
    )
    op.drop_constraint(
        'fk_conversation_anchor_agent_run_id_agent_run',
        'conversation_anchor',
        schema='public',
        type_='foreignkey',
    )
    op.drop_column('conversation_anchor', 'interaction_id', schema='public')
    op.drop_column('conversation_anchor', 'schedule_id', schema='public')
    op.drop_column('conversation_anchor', 'agent_run_id', schema='public')

    op.drop_index(
        'ix_conversation_turn_agent_run_id',
        table_name='conversation_turn',
        schema='public',
    )
    op.drop_constraint(
        'fk_conversation_turn_agent_run_id_agent_run',
        'conversation_turn',
        schema='public',
        type_='foreignkey',
    )
    op.drop_column('conversation_turn', 'agent_run_id', schema='public')

    op.drop_table('agent_run_steer', schema='public')
    op.drop_table('agent_run_attempt', schema='public')
    op.drop_table('agent_run_executor', schema='public')

    op.drop_constraint(
        'fk_agent_run_interaction_id_interaction',
        'agent_run',
        schema='public',
        type_='foreignkey',
    )
    op.drop_constraint(
        'fk_agent_run_callback_id_trigger_callback',
        'agent_run',
        schema='public',
        type_='foreignkey',
    )
    op.drop_table('interaction_approval', schema='public')
    op.drop_table('interaction', schema='public')
    op.drop_table('trigger_callback', schema='public')
    op.drop_table('agent_run', schema='public')
    op.drop_table('trigger_webhook', schema='public')
    op.drop_table('trigger_schedule', schema='public')
