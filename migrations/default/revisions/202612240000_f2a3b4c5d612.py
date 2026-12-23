"""Keep tasks, and record the schedules, runs and cards that belong to one."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = 'f2a3b4c5d612'
down_revision = 'e1f2a3b4c511'
branch_labels = None
depends_on = None

_OPEN = sa.text("status IN ('active', 'suggested')")
_LINKED = {
    'agent_run': (['task_id', 'created_at'], 'SET NULL'),
    'trigger_schedule': (['task_id'], 'CASCADE'),
    'interaction': (['task_id'], 'CASCADE'),
}


def upgrade() -> None:
    op.create_table(
        'task',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('chat_id', sa.UUID(), nullable=False),
        sa.Column(
            'thread_key',
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column('account_id', sa.UUID(), nullable=True),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('goal', sa.Text(), nullable=False),
        sa.Column('done_when', sa.Text(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        sa.Column('completion', sa.Text(), nullable=False),
        sa.Column('summary', sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column('until_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('idempotency_key', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('active', 'cancelled', 'done', 'expired', 'suggested')",
            name='ck_task_status_known',
        ),
        sa.CheckConstraint(
            "completion IN ('auto', 'review')",
            name='ck_task_completion_known',
        ),
        sa.CheckConstraint(
            "(closed_at IS NOT NULL) = (status IN ('done', 'cancelled', 'expired'))",
            name='ck_task_closed_is_final',
        ),
        sa.CheckConstraint(
            "until_at > created_at AND until_at <= created_at + interval '4320 hours'",
            name='ck_task_until_bounds',
        ),
        sa.ForeignKeyConstraint(
            ['chat_id'],
            ['public.chat.id'],
            name='fk_task_chat_id_chat',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_task_account_id_identity_account',
            ondelete='SET NULL',
        ),
        sa.PrimaryKeyConstraint('id', name='pk_task'),
        sa.UniqueConstraint('created_by', 'idempotency_key', name='uq_task_created_by'),
        schema='public',
    )
    op.create_index(
        'ix_task_open_chat',
        'task',
        ['chat_id', 'created_at'],
        schema='public',
        postgresql_where=_OPEN,
    )
    op.create_index(
        'ix_task_open_until',
        'task',
        ['until_at'],
        schema='public',
        postgresql_where=_OPEN,
    )
    op.create_table(
        'task_event',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('task_id', sa.UUID(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('actor', sa.Text(), nullable=False),
        sa.Column('account_id', sa.UUID(), nullable=True),
        sa.Column(
            'detail',
            postgresql.JSONB(none_as_null=True),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('accepted', 'cancelled', 'done', 'expired', 'extended', 'reopened')",
            name='ck_task_event_kind_known',
        ),
        sa.CheckConstraint(
            "actor IN ('agent', 'system', 'user')",
            name='ck_task_event_actor_known',
        ),
        sa.ForeignKeyConstraint(
            ['task_id'],
            ['public.task.id'],
            name='fk_task_event_task_id_task',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_task_event_account_id_identity_account',
            ondelete='SET NULL',
        ),
        sa.PrimaryKeyConstraint('id', name='pk_task_event'),
        schema='public',
    )
    op.create_index(
        'ix_task_event_task_id',
        'task_event',
        ['task_id', 'created_at'],
        schema='public',
    )
    for table, (columns, ondelete) in _LINKED.items():
        op.add_column(
            table,
            sa.Column('task_id', sa.UUID(), nullable=True),
            schema='public',
        )
        op.create_foreign_key(
            f'fk_{table}_task_id_task',
            table,
            'task',
            ['task_id'],
            ['id'],
            source_schema='public',
            referent_schema='public',
            ondelete=ondelete,
        )
        op.create_index(
            f'ix_{table}_task_id',
            table,
            columns,
            schema='public',
            postgresql_where=sa.text('task_id IS NOT NULL'),
        )
    op.create_index(
        'uq_interaction_pending_review',
        'interaction',
        ['task_id'],
        unique=True,
        schema='public',
        postgresql_where=sa.text("kind = 'review' AND status = 'pending'"),
    )
    _kinds('ask_user', 'options', 'propose_action', 'review')
    op.create_check_constraint(
        'ck_interaction_review_requires_task',
        'interaction',
        "kind != 'review' OR task_id IS NOT NULL",
        schema='public',
    )


def _kinds(*kinds: str) -> None:
    op.drop_constraint(
        'ck_interaction_kind_known',
        'interaction',
        schema='public',
        type_='check',
    )
    op.create_check_constraint(
        'ck_interaction_kind_known',
        'interaction',
        sa.column('kind').in_(kinds),
        schema='public',
    )


def downgrade() -> None:
    # NOTE: without its task a check has no end date, so v0.17 must not go on running it
    op.execute("""
        UPDATE public.trigger_schedule SET status = 'cancelled', next_run_at = NULL
        WHERE task_id IS NOT NULL AND status IN ('active', 'paused')
    """)
    op.drop_constraint(
        'ck_interaction_review_requires_task',
        'interaction',
        schema='public',
        type_='check',
    )
    op.drop_index(
        'uq_interaction_pending_review',
        table_name='interaction',
        schema='public',
    )
    # NOTE: v0.17 cannot read the kind 'review', and nothing there could act on an answer
    op.execute("""
        UPDATE public.interaction SET kind = 'options',
            status = CASE WHEN status IN ('pending', 'resolved')
                THEN 'cancelled' ELSE status END
        WHERE kind = 'review'
    """)
    _kinds('ask_user', 'options', 'propose_action')
    for table in reversed(_LINKED):
        op.drop_index(f'ix_{table}_task_id', table_name=table, schema='public')
        op.drop_constraint(
            f'fk_{table}_task_id_task',
            table,
            schema='public',
            type_='foreignkey',
        )
        op.drop_column(table, 'task_id', schema='public')
    op.drop_table('task_event', schema='public')
    op.drop_table('task', schema='public')
