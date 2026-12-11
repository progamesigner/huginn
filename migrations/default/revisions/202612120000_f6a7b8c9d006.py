import sqlalchemy as sa
from alembic import op

revision = 'f6a7b8c9d006'
down_revision = 'e5f6a7b8c905'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agent_run',
        sa.Column(
            'resumes',
            sa.Boolean(),
            nullable=False,
            server_default=sa.text('false'),
        ),
        schema='public',
    )
    # NOTE: every chat turn is a run, so the sweep and the prune need their own indexes
    op.create_index(
        'ix_agent_run_api_open',
        'agent_run',
        ['created_at'],
        schema='public',
        postgresql_where=sa.text("runtime_kind = 'api' AND finished_at IS NULL"),
    )
    op.create_index(
        'ix_agent_run_turn_finished',
        'agent_run',
        ['finished_at'],
        schema='public',
        postgresql_where=sa.text(
            "runtime_kind = 'api' AND kind = 'turn' AND finished_at IS NOT NULL",
        ),
    )


def downgrade() -> None:
    op.drop_index('ix_agent_run_turn_finished', 'agent_run', schema='public')
    op.drop_index('ix_agent_run_api_open', 'agent_run', schema='public')
    op.drop_column('agent_run', 'resumes', schema='public')
