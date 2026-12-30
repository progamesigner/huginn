"""Remove the old conversation copies and their downgrade guards."""

from alembic import op

revision = '5e6f7a8b9c24'
down_revision = '4d5e6f7a8b23'
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in (
        'conversation',
        'conversation_event',
        'conversation_event_blob',
        'conversation_event_message',
        'conversation_session',
        'message_push',
    ):
        op.execute(f'DROP TRIGGER event_store_dirty ON public.{table}')
    op.execute('DROP FUNCTION public.conversation_event_store_dirty()')
    for action in ('insert', 'update', 'delete'):
        name = f'conversation_event_store_account_{action}'
        op.execute(f'DROP TRIGGER {name} ON public.identity_account')
        op.execute(f'DROP FUNCTION public.{name}()')
    for table in (
        'legacy_conversation_anchor',
        'legacy_conversation_part',
        'legacy_conversation_session',
        'legacy_conversation_turn',
        'legacy_message_owner',
        'conversation_event_store_meta',
    ):
        op.drop_table(table, schema='public')


def downgrade() -> None:
    raise RuntimeError(
        'Cannot recreate the deleted conversation copies. To recover them, restore the pre-upgrade backup.',
    )
