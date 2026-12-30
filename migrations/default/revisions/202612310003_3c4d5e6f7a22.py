"""Validate invite and schedule kinds and attempt counters."""

from alembic import op

revision = '3c4d5e6f7a22'
down_revision = '2b3c4d5e6f21'
branch_labels = None
depends_on = None

_CHECKS = (
    (
        'identity_invite',
        'kind_known',
        "kind IN ('link', 'register_new', 'register_existing')",
    ),
    ('trigger_schedule', 'kind_format', 'kind COLLATE "C" ~ \'^[a-z0-9._:-]{1,64}$\''),
    ('trigger_schedule', 'max_attempts_positive', 'max_attempts > 0'),
    ('agent_run', 'attempt_count_nonnegative', 'attempt_count >= 0'),
    ('agent_run', 'max_attempts_positive', 'max_attempts > 0'),
)


def upgrade() -> None:
    for table, name, condition in _CHECKS:
        op.create_check_constraint(
            f'ck_{table}_{name}',
            table,
            condition,
            schema='public',
        )


def downgrade() -> None:
    for table, name, _ in _CHECKS:
        op.drop_constraint(f'ck_{table}_{name}', table, schema='public', type_='check')
