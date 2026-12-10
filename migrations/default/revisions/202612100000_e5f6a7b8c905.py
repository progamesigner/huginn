import sqlalchemy as sa
from alembic import op

revision = 'e5f6a7b8c905'
down_revision = 'd4e5f6a7b804'
branch_labels = None
depends_on = None

_ANCHOR_KINDS = (
    "kind IN ('external_push', 'interaction', 'run_notify', 'run_result', "
    "'schedule_report', 'trigger_alert', 'turn_reply')"
)
_ANCHOR_KINDS_WITH_PROGRESS = (
    "kind IN ('external_push', 'interaction', 'run_notify', 'run_progress', "
    "'run_result', 'schedule_report', 'trigger_alert', 'turn_reply')"
)


def upgrade() -> None:
    # NOTE: existing runs take the old fixed window, so nothing needs a backfill
    op.add_column(
        'agent_run',
        sa.Column(
            'claim_timeout_s',
            sa.Integer(),
            nullable=False,
            server_default=sa.text('45'),
        ),
        schema='public',
    )
    op.create_check_constraint(
        'ck_agent_run_claim_timeout_positive',
        'agent_run',
        'claim_timeout_s > 0',
        schema='public',
    )
    _anchor_kinds(_ANCHOR_KINDS_WITH_PROGRESS)


def downgrade() -> None:
    op.execute("DELETE FROM public.conversation_anchor WHERE kind = 'run_progress'")
    _anchor_kinds(_ANCHOR_KINDS)
    op.drop_constraint(
        'ck_agent_run_claim_timeout_positive',
        'agent_run',
        schema='public',
        type_='check',
    )
    op.drop_column('agent_run', 'claim_timeout_s', schema='public')


def _anchor_kinds(condition: str) -> None:
    op.drop_constraint(
        'ck_conversation_anchor_kind_known',
        'conversation_anchor',
        schema='public',
        type_='check',
    )
    op.create_check_constraint(
        'ck_conversation_anchor_kind_known',
        'conversation_anchor',
        condition,
        schema='public',
    )
