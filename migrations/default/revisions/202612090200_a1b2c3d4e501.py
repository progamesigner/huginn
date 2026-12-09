import sqlalchemy as sa
from alembic import op

from lib.database import GUID, Json, Timestamp

revision = 'a1b2c3d4e501'
down_revision = '4f70a3ec6871'
branch_labels = None
depends_on = None

_EMPTY_JSON = sa.text("'{}'::jsonb")


def upgrade() -> None:
    op.create_table(
        'identity_account',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('handle', sa.Text(), nullable=False),
        sa.Column('display_name', sa.Text(), nullable=False),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_identity_account'),
        sa.UniqueConstraint('handle', name='uq_identity_account_handle'),
        sa.CheckConstraint(
            "handle = lower(btrim(handle)) AND handle ~ '^[a-z0-9._-]{1,64}$' "
            "AND handle NOT IN ('.', '..')",
            name='ck_identity_account_handle_normalized',
        ),
        schema='public',
    )

    op.create_table(
        'identity_link',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=False),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('realm', sa.Text(), nullable=False),
        sa.Column('external_user_id', sa.Text(), nullable=False),
        sa.Column('profile', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column(
            'linked_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            'updated_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_identity_link'),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_identity_link_account_id_identity_account',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint(
            'provider',
            'realm',
            'external_user_id',
            name='uq_identity_link_provider',
        ),
        schema='public',
    )
    op.create_index(
        'ix_identity_link_account_provider',
        'identity_link',
        ['account_id', 'provider'],
        schema='public',
    )

    op.create_table(
        'identity_binding',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=False),
        sa.Column('service', sa.Text(), nullable=False),
        sa.Column('scope_key', sa.Text(), nullable=False),
        sa.Column('scope_value', sa.Text(), nullable=False),
        sa.Column(
            'is_exclusive',
            sa.Boolean(),
            nullable=False,
            server_default=sa.text('true'),
        ),
        sa.Column('approved_by', sa.Text(), nullable=False),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_identity_binding'),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_identity_binding_account_id_identity_account',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint(
            'account_id',
            'service',
            'scope_key',
            name='uq_identity_binding_account_id',
        ),
        schema='public',
    )
    op.create_index(
        'uq_identity_binding_exclusive',
        'identity_binding',
        ['service', 'scope_key', 'scope_value'],
        unique=True,
        postgresql_where=sa.text('is_exclusive IS TRUE'),
        schema='public',
    )
    op.create_index(
        'ix_identity_binding_account_id',
        'identity_binding',
        ['account_id'],
        schema='public',
    )

    op.create_table(
        'identity_audit_event',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('event_type', sa.Text(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('identity_link_id', GUID(), nullable=True),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('realm', sa.Text(), nullable=False),
        sa.Column(
            'occurred_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('metadata', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.PrimaryKeyConstraint('id', name='pk_identity_audit_event'),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_identity_audit_event_account_id_identity_account',
            ondelete='SET NULL',
        ),
        sa.ForeignKeyConstraint(
            ['identity_link_id'],
            ['public.identity_link.id'],
            name='fk_identity_audit_event_identity_link_id_identity_link',
            ondelete='SET NULL',
        ),
        schema='public',
    )
    op.create_index(
        'ix_identity_audit_event_account_occurred',
        'identity_audit_event',
        ['account_id', 'occurred_at'],
        schema='public',
    )
    op.create_index(
        'ix_identity_audit_event_link_id',
        'identity_audit_event',
        ['identity_link_id'],
        schema='public',
    )

    op.create_table(
        'identity_invite',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('account_id', GUID(), nullable=True),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('realm', sa.Text(), nullable=False),
        sa.Column('token_digest', sa.LargeBinary(), nullable=False),
        sa.Column('expires_at', Timestamp(), nullable=False),
        sa.Column('consumed_at', Timestamp(), nullable=True),
        sa.Column('revoked_at', Timestamp(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False, server_default='link'),
        sa.Column('reserved_handle', sa.Text(), nullable=True),
        sa.Column('pending_external_user_id', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='pk_identity_invite'),
        sa.ForeignKeyConstraint(
            ['account_id'],
            ['public.identity_account.id'],
            name='fk_identity_invite_account_id_identity_account',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint('token_digest', name='uq_identity_invite_token_digest'),
        sa.CheckConstraint(
            'NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL)',
            name='ck_identity_invite_terminal_state',
        ),
        schema='public',
    )
    op.create_index(
        'ix_identity_invite_account_created',
        'identity_invite',
        ['account_id', 'created_at'],
        schema='public',
    )

    op.create_table(
        'identity_invite_binding',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('invite_id', GUID(), nullable=False),
        sa.Column('service', sa.Text(), nullable=False),
        sa.Column('scope_key', sa.Text(), nullable=False),
        sa.Column('scope_value', sa.Text(), nullable=False),
        sa.Column(
            'is_exclusive',
            sa.Boolean(),
            nullable=False,
            server_default=sa.text('true'),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_identity_invite_binding'),
        sa.ForeignKeyConstraint(
            ['invite_id'],
            ['public.identity_invite.id'],
            name='fk_identity_invite_binding_invite_id_identity_invite',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint(
            'invite_id',
            'service',
            'scope_key',
            name='uq_identity_invite_binding_invite_id',
        ),
        schema='public',
    )
    op.create_index(
        'ix_identity_invite_binding_service_value',
        'identity_invite_binding',
        ['service', 'scope_key', 'scope_value'],
        schema='public',
    )

    op.create_table(
        'blob',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('sha256', sa.Text(), nullable=False),
        sa.Column('mime', sa.Text(), nullable=False),
        sa.Column('size_bytes', sa.BigInteger(), nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=True),
        sa.Column('storage_key', sa.Text(), nullable=True),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('filename', sa.Text(), nullable=True),
        sa.Column('expires_at', Timestamp(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_blob'),
        sa.UniqueConstraint('sha256', name='uq_blob_sha256'),
        sa.CheckConstraint(
            "kind IN ('audio', 'document', 'image', 'video')",
            name='ck_blob_kind_known',
        ),
        sa.CheckConstraint('size_bytes > 0', name='ck_blob_size_positive'),
        sa.CheckConstraint(
            'num_nonnulls(data, storage_key) = 1',
            name='ck_blob_single_storage_backend',
        ),
        schema='public',
    )
    op.create_index(
        'ix_blob_expires_at',
        'blob',
        ['expires_at'],
        postgresql_where=sa.text('expires_at IS NOT NULL'),
        schema='public',
    )

    op.create_table(
        'blob_grant',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('blob_id', GUID(), nullable=False),
        sa.Column('owner', sa.Text(), nullable=False),
        sa.Column('filename', sa.Text(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_blob_grant'),
        sa.ForeignKeyConstraint(
            ['blob_id'],
            ['public.blob.id'],
            name='fk_blob_grant_blob_id_blob',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint('blob_id', 'owner', name='uq_blob_grant_blob_id'),
        schema='public',
    )
    op.create_index(
        'ix_blob_grant_owner',
        'blob_grant',
        ['owner'],
        schema='public',
    )

    # Copy existing durable identity and blob records into normalized singular tables.
    op.execute(
        """
        INSERT INTO public.identity_account (id, handle, display_name, created_at, updated_at)
        SELECT id, handle, display_name, created_at, updated_at
        FROM public.users
        """,
    )
    op.execute(
        """
        INSERT INTO public.identity_binding
            (id, account_id, service, scope_key, scope_value, is_exclusive, approved_by, created_at, updated_at)
        SELECT id, id, 'muninn', 'user', memory_scope, true, 'migration', created_at, updated_at
        FROM public.users
        WHERE memory_scope IS NOT NULL
        """,
    )
    op.execute(
        """
        INSERT INTO public.identity_link
            (id, account_id, provider, realm, external_user_id, profile, linked_at, updated_at)
        SELECT id, user_id, provider, realm, external_user_id, profile, linked_at, updated_at
        FROM public.external_identities
        """,
    )
    op.execute(
        """
        INSERT INTO public.identity_audit_event
            (id, event_type, account_id, identity_link_id, provider, realm, occurred_at, metadata)
        SELECT
            e.id,
            e.event_type,
            e.user_id,
            CASE WHEN l.id IS NOT NULL THEN e.external_identity_id ELSE NULL END,
            e.provider,
            e.realm,
            e.occurred_at,
            e.metadata
        FROM public.identity_audit_events e
        LEFT JOIN public.identity_link l ON l.id = e.external_identity_id
        """,
    )
    op.execute(
        """
        INSERT INTO public.identity_invite
            (id, account_id, provider, realm, token_digest, expires_at, consumed_at,
             revoked_at, created_at, created_by, kind, reserved_handle, pending_external_user_id)
        SELECT
            id, user_id, provider, realm, token_digest, expires_at, consumed_at,
            revoked_at, created_at, created_by, kind, reserved_handle, pending_external_user_id
        FROM public.identity_link_invites
        """,
    )
    op.execute(
        """
        INSERT INTO public.identity_invite_binding
            (id, invite_id, service, scope_key, scope_value, is_exclusive)
        SELECT id, id, 'muninn', 'user', memory_scope, true
        FROM public.identity_link_invites
        WHERE memory_scope IS NOT NULL
        """,
    )
    op.execute(
        """
        INSERT INTO public.blob
            (id, sha256, mime, size_bytes, data, storage_key, kind, filename, expires_at, created_at)
        SELECT id, sha256, mime, size, data, NULL, kind, filename, expires_at, created_at
        FROM public.blobs
        """,
    )
    op.execute(
        """
        INSERT INTO public.blob_grant (id, blob_id, owner, filename, created_at)
        SELECT id, blob_id, owner, filename, created_at
        FROM public.blob_grants
        """,
    )

    op.drop_table('identity_link_invites', schema='public')
    op.drop_table('identity_audit_events', schema='public')
    op.drop_table('external_identities', schema='public')
    op.drop_table('users', schema='public')
    op.drop_table('blob_grants', schema='public')
    op.drop_table('blobs', schema='public')


def downgrade() -> None:
    op.create_table(
        'users',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('handle', sa.Text(), nullable=False),
        sa.Column('display_name', sa.Text(), nullable=False),
        sa.Column('memory_scope', sa.Text(), nullable=False),
        sa.Column('created_at', Timestamp(), nullable=False),
        sa.Column('updated_at', Timestamp(), nullable=False),
        sa.PrimaryKeyConstraint('id', name='pk_users'),
        sa.UniqueConstraint('handle', name='uq_users_handle'),
        sa.UniqueConstraint('memory_scope', name='uq_users_memory_scope'),
        sa.CheckConstraint(
            "handle = lower(btrim(handle)) AND handle ~ '^[a-z0-9._-]{1,64}$' "
            "AND handle NOT IN ('.', '..')",
            name='ck_users_handle_normalized',
        ),
        schema='public',
    )
    op.create_table(
        'external_identities',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('user_id', GUID(), nullable=False),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('realm', sa.Text(), nullable=False),
        sa.Column('external_user_id', sa.Text(), nullable=False),
        sa.Column('profile', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.Column(
            'linked_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            'updated_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_external_identities'),
        sa.ForeignKeyConstraint(
            ['user_id'],
            ['public.users.id'],
            name='fk_external_identities_user_id_users',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint(
            'provider',
            'realm',
            'external_user_id',
            name='uq_external_identities_provider',
        ),
        schema='public',
    )
    op.create_index(
        'ix_external_identities_user_provider',
        'external_identities',
        ['user_id', 'provider'],
        schema='public',
    )
    op.create_table(
        'identity_audit_events',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('event_type', sa.Text(), nullable=False),
        sa.Column('user_id', GUID(), nullable=True),
        sa.Column('external_identity_id', GUID(), nullable=True),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('realm', sa.Text(), nullable=False),
        sa.Column(
            'occurred_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('metadata', Json(), nullable=False, server_default=_EMPTY_JSON),
        sa.PrimaryKeyConstraint('id', name='pk_identity_audit_events'),
        sa.ForeignKeyConstraint(
            ['user_id'],
            ['public.users.id'],
            name='fk_identity_audit_events_user_id_users',
            ondelete='SET NULL',
        ),
        schema='public',
    )
    op.create_index(
        'ix_identity_audit_events_user_occurred',
        'identity_audit_events',
        ['user_id', 'occurred_at'],
        schema='public',
    )
    op.create_table(
        'identity_link_invites',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('user_id', GUID(), nullable=True),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('realm', sa.Text(), nullable=False),
        sa.Column('token_digest', sa.LargeBinary(), nullable=False),
        sa.Column('expires_at', Timestamp(), nullable=False),
        sa.Column('consumed_at', Timestamp(), nullable=True),
        sa.Column('revoked_at', Timestamp(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column('created_by', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False, server_default='link'),
        sa.Column('memory_scope', sa.Text(), nullable=True),
        sa.Column('reserved_handle', sa.Text(), nullable=True),
        sa.Column('pending_external_user_id', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('id', name='pk_identity_link_invites'),
        sa.ForeignKeyConstraint(
            ['user_id'],
            ['public.users.id'],
            name='fk_identity_link_invites_user_id_users',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint(
            'token_digest',
            name='uq_identity_link_invites_token_digest',
        ),
        sa.CheckConstraint(
            'NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL)',
            name='ck_identity_link_invites_terminal_state',
        ),
        schema='public',
    )
    op.create_index(
        'ix_identity_link_invites_user_created',
        'identity_link_invites',
        ['user_id', 'created_at'],
        schema='public',
    )
    op.create_table(
        'blobs',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('sha256', sa.Text(), nullable=False),
        sa.Column('mime', sa.Text(), nullable=False),
        sa.Column('size', sa.Integer(), nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('filename', sa.Text(), nullable=True),
        sa.Column('expires_at', Timestamp(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_blobs'),
        sa.UniqueConstraint('sha256', name='uq_blobs_sha256'),
        sa.CheckConstraint(
            "kind IN ('audio', 'document', 'image', 'video')",
            name='ck_blobs_kind_known',
        ),
        schema='public',
    )
    op.create_index('ix_blobs_expires_at', 'blobs', ['expires_at'], schema='public')
    op.create_table(
        'blob_grants',
        sa.Column('id', GUID(), nullable=False),
        sa.Column('blob_id', GUID(), nullable=False),
        sa.Column('owner', sa.Text(), nullable=False),
        sa.Column('filename', sa.Text(), nullable=True),
        sa.Column(
            'created_at',
            Timestamp(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint('id', name='pk_blob_grants'),
        sa.ForeignKeyConstraint(
            ['blob_id'],
            ['public.blobs.id'],
            name='fk_blob_grants_blob_id_blobs',
            ondelete='CASCADE',
        ),
        sa.UniqueConstraint('blob_id', 'owner', name='uq_blob_grants_blob_id'),
        schema='public',
    )

    op.execute(
        """
        INSERT INTO public.users (id, handle, display_name, memory_scope, created_at, updated_at)
        SELECT a.id, a.handle, a.display_name, COALESCE(b.scope_value, a.handle), a.created_at, a.updated_at
        FROM public.identity_account a
        LEFT JOIN public.identity_binding b
            ON b.account_id = a.id AND b.service = 'muninn' AND b.scope_key = 'user'
        """,
    )
    op.execute(
        """
        INSERT INTO public.external_identities
            (id, user_id, provider, realm, external_user_id, profile, linked_at, updated_at)
        SELECT id, account_id, provider, realm, external_user_id, profile, linked_at, updated_at
        FROM public.identity_link
        """,
    )
    op.execute(
        """
        INSERT INTO public.identity_audit_events
            (id, event_type, user_id, external_identity_id, provider, realm, occurred_at, metadata)
        SELECT id, event_type, account_id, identity_link_id, provider, realm, occurred_at, metadata
        FROM public.identity_audit_event
        """,
    )
    op.execute(
        """
        INSERT INTO public.identity_link_invites
            (id, user_id, provider, realm, token_digest, expires_at, consumed_at,
             revoked_at, created_at, created_by, kind, memory_scope, reserved_handle, pending_external_user_id)
        SELECT
            i.id, i.account_id, i.provider, i.realm, i.token_digest, i.expires_at, i.consumed_at,
            i.revoked_at, i.created_at, i.created_by, i.kind, b.scope_value, i.reserved_handle,
            i.pending_external_user_id
        FROM public.identity_invite i
        LEFT JOIN public.identity_invite_binding b
            ON b.invite_id = i.id AND b.service = 'muninn' AND b.scope_key = 'user'
        """,
    )
    op.execute(
        """
        INSERT INTO public.blobs
            (id, sha256, mime, size, data, kind, filename, expires_at, created_at)
        SELECT id, sha256, mime, size_bytes, COALESCE(data, ''::bytea), kind, filename, expires_at, created_at
        FROM public.blob
        """,
    )
    op.execute(
        """
        INSERT INTO public.blob_grants (id, blob_id, owner, filename, created_at)
        SELECT id, blob_id, owner, filename, created_at
        FROM public.blob_grant
        """,
    )

    op.drop_table('blob_grant', schema='public')
    op.drop_table('blob', schema='public')
    op.drop_table('identity_invite_binding', schema='public')
    op.drop_table('identity_invite', schema='public')
    op.drop_table('identity_audit_event', schema='public')
    op.drop_table('identity_binding', schema='public')
    op.drop_table('identity_link', schema='public')
    op.drop_table('identity_account', schema='public')
