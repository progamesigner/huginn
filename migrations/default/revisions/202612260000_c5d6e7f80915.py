"""Queue turns by topic and retain the identity of inbound updates."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = 'c5d6e7f80915'
down_revision = 'b4c5d6e7f814'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('agent_run', sa.Column('topic_key', sa.Text()), schema='public')
    op.create_index(
        'ix_agent_run_topic_holder',
        'agent_run',
        ['topic_key'],
        unique=True,
        postgresql_where=sa.text(
            "finished_at IS NULL AND status IN ('running', 'cancelled')",
        ),
        schema='public',
    )
    op.create_index(
        'ix_agent_run_claim',
        'agent_run',
        ['not_before_at', 'id'],
        postgresql_where=sa.text("runtime_kind = 'api' AND finished_at IS NULL"),
        schema='public',
    )
    op.create_table(
        'turn_input',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('run_id', sa.UUID(), nullable=False),
        sa.Column('channel', sa.Text(), nullable=False),
        sa.Column('update_id', sa.BigInteger(), nullable=False),
        sa.Column('message', JSONB()),
        sa.Column('event_id', sa.UUID()),
        sa.PrimaryKeyConstraint('id', name='pk_turn_input'),
        sa.ForeignKeyConstraint(
            ['run_id'],
            ['public.agent_run.id'],
            name='fk_turn_input_run_id_agent_run',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['event_id'],
            ['public.conversation_event.id'],
            name='fk_turn_input_event_id_conversation_event',
            ondelete='SET NULL',
        ),
        sa.UniqueConstraint('channel', 'update_id', name='uq_turn_input_channel'),
        schema='public',
    )
    op.create_index('ix_turn_input_run_id', 'turn_input', ['run_id'], schema='public')


def downgrade() -> None:
    op.execute('LOCK TABLE public.agent_run IN ACCESS EXCLUSIVE MODE')
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM public.agent_run WHERE runtime_kind = 'api' "
            "AND ((kind IN ('turn', 'job') AND finished_at IS NULL) "
            "OR (kind = 'turn' AND created_by LIKE 'http:%' "
            "AND output -> 'http_pending' IS NOT NULL)))",
        ),
    ):
        raise RuntimeError(
            'Drain unfinished API turns, jobs and pending HTTP outcomes before downgrading',
        )
    op.drop_table('turn_input', schema='public')
    op.drop_index('ix_agent_run_claim', table_name='agent_run', schema='public')
    op.drop_index('ix_agent_run_topic_holder', table_name='agent_run', schema='public')
    op.drop_column('agent_run', 'topic_key', schema='public')
