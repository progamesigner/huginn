"""Index schedule and run references and reuse existing unique indexes."""

import sqlalchemy as sa
from alembic import op

revision = '2b3c4d5e6f21'
down_revision = '1a2b3c4d5e20'
branch_labels = None
depends_on = None

_REFERENCES = (
    ('agent_run', 'schedule_id'),
    ('conversation_event', 'trigger_schedule_id'),
    ('trigger_callback', 'parent_run_id'),
)
_REDUNDANT = (
    ('identity_binding', 'account_id'),
    ('legacy_conversation_session', 'conversation_id'),
)


def upgrade() -> None:
    for table, column in _REFERENCES:
        op.create_index(
            f'ix_{table}_{column}',
            table,
            [column],
            schema='public',
            postgresql_where=sa.text(f'{column} IS NOT NULL'),
        )
    for table, column in _REDUNDANT:
        op.drop_index(f'ix_{table}_{column}', schema='public')


def downgrade() -> None:
    for table, column in _REDUNDANT:
        op.create_index(f'ix_{table}_{column}', table, [column], schema='public')
    for table, column in _REFERENCES:
        op.drop_index(f'ix_{table}_{column}', schema='public')
