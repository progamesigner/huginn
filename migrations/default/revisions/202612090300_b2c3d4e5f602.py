import sqlalchemy as sa
from alembic import op

from lib.database import GUID, Json, Timestamp

revision = 'b2c3d4e5f602'
down_revision = 'a1b2c3d4e501'
branch_labels = None
depends_on = None

_EMPTY_JSON = sa.text("'{}'::jsonb")


def upgrade() -> None:
    op.create_table(
        'conversation',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('channel', sa.Text(), nullable=False),
        sa.Column('chat_id', sa.Text(), nullable=False),
        sa.Column('paused_at', Timestamp(), nullable=True),
        sa.Column('compact_version', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('summarized_through_turn_id', GUID(), nullable=True),
        sa.Column('reset_through_turn_id', GUID(), nullable=True),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_conversation'),
        sa.UniqueConstraint('channel', 'chat_id', name='uq_conversation_channel'),
        schema='public',
    )

    op.create_table(
        'conversation_turn',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('usage', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_conversation_turn'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversation.id'],
            name='fk_conversation_turn_conversation_id_conversation',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_conversation_turn_account_id_identity_account',
            ondelete='SET NULL',
        ),
        schema='public',
    )
    op.create_index(
        'ix_conversation_turn_conversation_id',
        'conversation_turn',
        ['conversation_id', 'id'],
        schema='public',
    )
    op.create_index(
        'ix_conversation_turn_account_id',
        'conversation_turn',
        ['account_id'],
        postgresql_where=sa.text('account_id IS NOT NULL'),
        schema='public',
    )

    op.create_foreign_key(
        'fk_conversation_summarized_through_turn_id_conversation_turn',
        'conversation',
        'conversation_turn',
        ['summarized_through_turn_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )
    op.create_foreign_key(
        'fk_conversation_reset_through_turn_id_conversation_turn',
        'conversation',
        'conversation_turn',
        ['reset_through_turn_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )

    op.create_table(
        'conversation_part',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('turn_id', GUID(), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('role', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('blob_id', GUID(), nullable=True),
        sa.Column('payload', Json(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_conversation_part'),
        sa.ForeignKeyConstraint(
            ['turn_id'],
            ['public.conversation_turn.id'],
            name='fk_conversation_part_turn_id_conversation_turn',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['blob_id'],
            ['public.blob.id'],
            name='fk_conversation_part_blob_id_blob',
            ondelete='SET NULL',
        ),
        sa.UniqueConstraint('turn_id', 'seq', name='uq_conversation_part_turn_id'),
        sa.CheckConstraint(
            "role IN ('assistant', 'system', 'tool', 'user')",
            name='ck_conversation_part_role_known',
        ),
        sa.CheckConstraint(
            "kind IN ('audio', 'block', 'document', 'image', 'summary', 'text', "
            "'tool_call', 'tool_result', 'video')",
            name='ck_conversation_part_kind_known',
        ),
        schema='public',
    )
    op.create_index(
        'ix_conversation_part_blob_id',
        'conversation_part',
        ['blob_id'],
        postgresql_where=sa.text('blob_id IS NOT NULL'),
        schema='public',
    )

    op.create_table(
        'conversation_session',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('executor', sa.Text(), nullable=True),
        sa.Column('external_session_id', sa.Text(), nullable=True),
        sa.Column('last_seen_turn_id', GUID(), nullable=True),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_conversation_session'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversation.id'],
            name='fk_conversation_session_conversation_id_conversation',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['last_seen_turn_id'],
            ['public.conversation_turn.id'],
            name='fk_conversation_session_last_seen_turn_id_conversation_turn',
            ondelete='SET NULL',
        ),
        sa.UniqueConstraint(
            'conversation_id',
            'agent',
            name='uq_conversation_session_conversation_id',
        ),
        schema='public',
    )
    op.create_index(
        'ix_conversation_session_conversation_id',
        'conversation_session',
        ['conversation_id'],
        schema='public',
    )

    op.create_table(
        'conversation_anchor',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('external_message_id', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('agent', sa.Text(), nullable=True),
        sa.Column('turn_id', GUID(), nullable=True),
        sa.Column('context', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('expires_at', Timestamp(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='pk_conversation_anchor'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversation.id'],
            name='fk_conversation_anchor_conversation_id_conversation',
            ondelete='CASCADE',
        ),
        sa.ForeignKeyConstraint(
            ['turn_id'],
            ['public.conversation_turn.id'],
            name='fk_conversation_anchor_turn_id_conversation_turn',
            ondelete='SET NULL',
        ),
        sa.UniqueConstraint(
            'conversation_id',
            'external_message_id',
            name='uq_conversation_anchor_conversation_id',
        ),
        sa.CheckConstraint(
            "kind IN ('external_push', 'interaction', 'run_notify', 'run_result', "
            "'schedule_report', 'trigger_alert', 'turn_reply')",
            name='ck_conversation_anchor_kind_known',
        ),
        schema='public',
    )
    op.create_index(
        'ix_conversation_anchor_turn_id',
        'conversation_anchor',
        ['turn_id'],
        postgresql_where=sa.text('turn_id IS NOT NULL'),
        schema='public',
    )

    # Copy existing conversation, turn, and part rows into singular tables.
    op.execute(
        """
        INSERT INTO public.conversation
            (id, channel, chat_id, paused_at, compact_version,
             summarized_through_turn_id, reset_through_turn_id, created_at, updated_at)
        SELECT id, channel, chat_id, NULL, compact_version,
               NULL, NULL, created_at, updated_at
        FROM public.conversations
        """,
    )
    op.execute(
        """
        INSERT INTO public.conversation_turn
            (id, conversation_id, account_id, agent, usage, created_at)
        SELECT id, conversation_id, NULL, agent, usage, created_at
        FROM public.turns
        """,
    )
    op.execute(
        """
        UPDATE public.conversation c
        SET summarized_through_turn_id = old.summarized_through_turn_id,
            reset_through_turn_id = old.reset_through_turn_id
        FROM public.conversations old
        WHERE c.id = old.id
        """,
    )
    op.execute(
        """
        INSERT INTO public.conversation_part
            (id, turn_id, seq, role, kind, blob_id, payload)
        SELECT id, turn_id, seq, role, kind, NULL, payload
        FROM public.parts
        """,
    )

    op.drop_constraint(
        'fk_conversations_summarized_through_turn_id_turns',
        'conversations',
        schema='public',
        type_='foreignkey',
    )
    op.drop_constraint(
        'fk_conversations_reset_through_turn_id_turns',
        'conversations',
        schema='public',
        type_='foreignkey',
    )
    op.drop_table('parts', schema='public')
    op.drop_table('turns', schema='public')
    op.drop_table('conversations', schema='public')


def downgrade() -> None:
    op.create_table(
        'conversations',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('channel', sa.Text(), nullable=False),
        sa.Column('chat_id', sa.Text(), nullable=False),
        sa.Column('compact_version', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('summarized_through_turn_id', GUID(), nullable=True),
        sa.Column('reset_through_turn_id', GUID(), nullable=True),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_conversations'),
        sa.UniqueConstraint('channel', 'chat_id', name='uq_conversations_channel'),
        schema='public',
    )
    op.create_table(
        'turns',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('conversation_id', GUID(), nullable=False),
        sa.Column('agent', sa.Text(), nullable=False),
        sa.Column('usage', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_turns'),
        sa.ForeignKeyConstraint(
            ['conversation_id'],
            ['public.conversations.id'],
            name='fk_turns_conversation_id_conversations',
            ondelete='CASCADE',
        ),
        schema='public',
    )
    op.create_index(
        'ix_turns_conversation_id',
        'turns',
        ['conversation_id', 'id'],
        schema='public',
    )
    op.create_foreign_key(
        'fk_conversations_summarized_through_turn_id_turns',
        'conversations',
        'turns',
        ['summarized_through_turn_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )
    op.create_foreign_key(
        'fk_conversations_reset_through_turn_id_turns',
        'conversations',
        'turns',
        ['reset_through_turn_id'],
        ['id'],
        source_schema='public',
        referent_schema='public',
        ondelete='SET NULL',
    )
    op.create_table(
        'parts',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('turn_id', GUID(), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('role', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('payload', Json(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_parts'),
        sa.ForeignKeyConstraint(
            ['turn_id'],
            ['public.turns.id'],
            name='fk_parts_turn_id_turns',
            ondelete='CASCADE',
        ),
        sa.CheckConstraint(
            "role IN ('assistant', 'system', 'tool', 'user')",
            name='ck_parts_role_known',
        ),
        sa.CheckConstraint(
            "kind IN ('audio', 'document', 'image', 'summary', 'text', "
            "'tool_call', 'tool_result', 'video')",
            name='ck_parts_kind_known',
        ),
        schema='public',
    )
    op.create_index('ix_parts_turn_id', 'parts', ['turn_id', 'seq'], schema='public')

    op.execute(
        """
        INSERT INTO public.conversations
            (id, channel, chat_id, compact_version,
             summarized_through_turn_id, reset_through_turn_id, created_at, updated_at)
        SELECT id, channel, chat_id, compact_version, NULL, NULL, created_at, updated_at
        FROM public.conversation
        """,
    )
    op.execute(
        """
        INSERT INTO public.turns (id, conversation_id, agent, usage, created_at)
        SELECT id, conversation_id, agent, usage, created_at
        FROM public.conversation_turn
        """,
    )
    op.execute(
        """
        UPDATE public.conversations old
        SET summarized_through_turn_id = c.summarized_through_turn_id,
            reset_through_turn_id = c.reset_through_turn_id
        FROM public.conversation c
        WHERE old.id = c.id
        """,
    )
    op.execute(
        """
        INSERT INTO public.parts (id, turn_id, seq, role, kind, payload)
        SELECT id, turn_id, seq, role, kind, payload
        FROM public.conversation_part
        WHERE kind != 'block'
        """,
    )

    op.drop_constraint(
        'fk_conversation_summarized_through_turn_id_conversation_turn',
        'conversation',
        schema='public',
        type_='foreignkey',
    )
    op.drop_constraint(
        'fk_conversation_reset_through_turn_id_conversation_turn',
        'conversation',
        schema='public',
        type_='foreignkey',
    )
    op.drop_table('conversation_anchor', schema='public')
    op.drop_table('conversation_session', schema='public')
    op.drop_table('conversation_part', schema='public')
    op.drop_table('conversation_turn', schema='public')
    op.drop_table('conversation', schema='public')
