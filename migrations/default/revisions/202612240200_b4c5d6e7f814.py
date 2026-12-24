"""Number the claims on a run, and keep the claim of the turn a run works inside."""

import sqlalchemy as sa
from alembic import op

revision = 'b4c5d6e7f814'
down_revision = 'a3b4c5d6e713'
branch_labels = None
depends_on = None

_FUNCTION = """
CREATE FUNCTION public.number_agent_run_claim() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.claim := OLD.claim + 1;
    RETURN NEW;
END
$$
"""
# NOTE: v0.18 claims runs in the same ways, so its takeovers count as well
_TRIGGER = """
CREATE TRIGGER number_agent_run_claim BEFORE UPDATE ON public.agent_run
FOR EACH ROW WHEN (
    NEW.status = 'running'
    AND (OLD.status <> 'running' OR NEW.attempt_count > OLD.attempt_count)
) EXECUTE FUNCTION public.number_agent_run_claim()
"""


def upgrade() -> None:
    op.add_column(
        'agent_run',
        sa.Column(
            'claim',
            sa.BigInteger(),
            server_default=sa.text('1'),
            nullable=False,
        ),
        schema='public',
    )
    op.add_column(
        'agent_run',
        sa.Column('parent_claim', sa.BigInteger(), nullable=True),
        schema='public',
    )
    op.execute(_FUNCTION)
    op.execute(_TRIGGER)


def downgrade() -> None:
    op.execute('DROP TRIGGER number_agent_run_claim ON public.agent_run')
    op.execute('DROP FUNCTION public.number_agent_run_claim()')
    op.drop_column('agent_run', 'parent_claim', schema='public')
    op.drop_column('agent_run', 'claim', schema='public')
