"""Explain optional run boundaries and parent claims."""

from alembic import op

revision = '4d5e6f7a8b23'
down_revision = '3c4d5e6f7a22'
branch_labels = None
depends_on = None

_COMMENTS = {
    'expires_at': 'NULL means there is no deadline for claiming the queued run.',
    'input_through_seq': 'NULL means no conversation input boundary has been recorded.',
    'parent_claim': 'NULL means this run is not tied to a particular claim of its parent.',
    'parent_run_id': 'NULL with a parent_claim means the parent was deleted.',
}


def upgrade() -> None:
    for column, comment in _COMMENTS.items():
        op.alter_column('agent_run', column, comment=comment, schema='public')


def downgrade() -> None:
    for column in _COMMENTS:
        op.alter_column('agent_run', column, comment=None, schema='public')
