"""Keep the last valid configuration document of each person."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = 'e1f2a3b4c511'
down_revision = 'd0e1f2a3b410'
branch_labels = None
depends_on = None

_RESTRICTED = """
SELECT
    (SELECT count(*) FROM public.agent_run WHERE finished_at IS NULL
        AND (origin_scope ?| ARRAY['denied_tools', 'participants']
            OR payload ?| ARRAY['denied_tools', 'participants'])),
    (SELECT count(*) FROM public.trigger_schedule
        WHERE status IN ('active', 'paused')
        AND origin_scope ?| ARRAY['denied_tools', 'participants']),
    (SELECT count(*) FROM public.trigger_callback
        WHERE revoked_at IS NULL AND expires_at > now() AND use_count < max_uses
        AND context ?| ARRAY['denied_tools', 'participants'])
"""


def upgrade() -> None:
    op.create_table(
        'config_document',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('source', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('path', sa.Text(), nullable=False),
        sa.Column('scope', sa.Text(), nullable=False),
        sa.Column('value', postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column('version', sa.Text(), nullable=True),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            '(value IS NULL) = (version IS NULL)',
            name='ck_config_document_value',
        ),
        sa.PrimaryKeyConstraint('id', name='pk_config_document'),
        schema='public',
    )
    op.create_index(
        'ix_config_document_key',
        'config_document',
        ['source', 'kind', 'path', 'scope'],
        unique=True,
        schema='public',
    )


def downgrade() -> None:
    context = op.get_context()
    if not context.as_sql and context.config is not None:
        runs, schedules, callbacks = op.get_bind().execute(sa.text(_RESTRICTED)).one()
        context.config.print_stdout(
            f'v0.15 ignores the tool limits stored with unfinished runs: {runs}, '
            f'schedules: {schedules}, callbacks: {callbacks}',
        )
    # NOTE: v0.15 refuses unknown origin fields, and puts a callback's context in its prompt
    op.execute("""
        DO $$
        DECLARE added text[] := ARRAY['denied_tools', 'participants', 'exclusive_bindings'];
        BEGIN
            UPDATE public.agent_run SET origin_scope = origin_scope - added
            WHERE origin_scope ?| added;
            UPDATE public.trigger_schedule SET origin_scope = origin_scope - added
            WHERE origin_scope ?| added;
            UPDATE public.trigger_callback SET context = context - added
            WHERE context ?| added;
        END $$;
    """)
    op.drop_table('config_document', schema='public')
