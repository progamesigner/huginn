from datetime import datetime
from typing import Annotated, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord, TimestampRecordMixin
from lib.database import Json, Timestamp

# NOTE: pydantic's JsonValue admits None, so SQLAlchemy infers a nullable column from
# the annotation alone; every JSON column here is NOT NULL and has to say so
_EMPTY_JSON = text("'{}'::jsonb")


class UserRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'identity_account'
    __table_args__ = (
        CheckConstraint(
            "locale IN ('zh-TW', 'zh-CN', 'en', 'ja', 'ko')",
            name='locale_known',
        ),
        CheckConstraint(
            'handle = lower(btrim(handle)) AND handle ~ '
            "'^[a-z0-9._-]{1,64}$' AND handle NOT IN ('.', '..')",
            name='handle_normalized',
        ),
    )

    locale: Mapped[Annotated[str | None, mapped_column(default=None)]]
    time_zone: Mapped[Annotated[str | None, mapped_column(default=None)]]
    handle: Mapped[Annotated[str, mapped_column(unique=True)]]
    display_name: Mapped[str]


class ExternalIdentityRecord(AppRecord):
    __tablename__ = 'identity_link'
    __table_args__ = (
        UniqueConstraint('provider', 'realm', 'external_user_id'),
        Index('ix_identity_link_account_provider', 'account_id', 'provider'),
    )

    account_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(UserRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    provider: Mapped[str]
    realm: Mapped[str]
    external_user_id: Mapped[str]
    profile: Mapped[
        Annotated[
            JsonValue,
            mapped_column(
                nullable=False,
                server_default=_EMPTY_JSON,
            ),
        ]
    ]
    linked_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    updated_at: Mapped[
        Annotated[
            datetime,
            mapped_column(
                server_default=func.now(),
                onupdate=func.now(),
            ),
        ]
    ]


class IdentityBindingRecord(TimestampRecordMixin, AppRecord):
    __tablename__ = 'identity_binding'
    __table_args__ = (
        UniqueConstraint('account_id', 'service', 'scope_key'),
        Index(
            'uq_identity_binding_exclusive',
            'service',
            'scope_key',
            'scope_value',
            unique=True,
            postgresql_where=text('is_exclusive IS TRUE'),
        ),
    )

    account_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(UserRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    service: Mapped[str]
    scope_key: Mapped[str]
    scope_value: Mapped[str]
    is_exclusive: Mapped[Annotated[bool, mapped_column(server_default=text('true'))]]
    approved_by: Mapped[str]


class IdentityAuditEventRecord(AppRecord):
    __tablename__ = 'identity_audit_event'
    __table_args__ = (
        Index('ix_identity_audit_event_account_occurred', 'account_id', 'occurred_at'),
        Index('ix_identity_audit_event_link_id', 'identity_link_id'),
    )

    event_type: Mapped[str]
    account_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey(UserRecord.id, ondelete='SET NULL'),
            ),
        ]
    ]
    identity_link_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey(ExternalIdentityRecord.id, ondelete='SET NULL'),
            ),
        ]
    ]
    provider: Mapped[str]
    realm: Mapped[str]
    occurred_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    # NOTE: Annotated drops a column name, and declarative classes reserve `metadata`
    metadata_ = cast(
        'Mapped[JsonValue]',
        mapped_column('metadata', Json, nullable=False, server_default=_EMPTY_JSON),
    )


class IdentityLinkInviteRecord(AppRecord):
    __tablename__ = 'identity_invite'
    __table_args__ = (
        CheckConstraint(
            "kind IN ('link', 'register_new', 'register_existing')",
            name='kind_known',
        ),
        UniqueConstraint('token_digest'),
        CheckConstraint(
            'NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL)',
            name='terminal_state',
        ),
        Index('ix_identity_invite_account_created', 'account_id', 'created_at'),
    )

    account_id: Mapped[
        Annotated[
            UUID | None,
            mapped_column(
                ForeignKey(UserRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    provider: Mapped[str]
    realm: Mapped[str]
    token_digest: Mapped[bytes]
    expires_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
    consumed_at: Mapped[Annotated[datetime | None, mapped_column(Timestamp())]]
    revoked_at: Mapped[Annotated[datetime | None, mapped_column(Timestamp())]]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
    created_by: Mapped[str]
    kind: Mapped[Annotated[str, mapped_column(server_default='link')]]
    reserved_handle: Mapped[str | None]
    pending_external_user_id: Mapped[str | None]


class IdentityInviteBindingRecord(AppRecord):
    __tablename__ = 'identity_invite_binding'
    __table_args__ = (
        UniqueConstraint('invite_id', 'service', 'scope_key'),
        Index(
            'ix_identity_invite_binding_service_value',
            'service',
            'scope_key',
            'scope_value',
        ),
    )

    invite_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(IdentityLinkInviteRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    service: Mapped[str]
    scope_key: Mapped[str]
    scope_value: Mapped[str]
    is_exclusive: Mapped[Annotated[bool, mapped_column(server_default=text('true'))]]
