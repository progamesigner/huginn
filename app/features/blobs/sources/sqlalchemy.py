from datetime import datetime
from typing import Annotated
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    UniqueConstraint,
    column,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord
from lib.database import Timestamp

_KINDS = ('audio', 'document', 'image', 'video')


class BlobRecord(AppRecord):
    __tablename__ = 'blob'
    __table_args__ = (
        UniqueConstraint('sha256'),
        CheckConstraint(column('kind').in_(_KINDS), name='kind_known'),
        CheckConstraint('size_bytes > 0', name='size_positive'),
        CheckConstraint(
            'num_nonnulls(data, storage_key) = 1',
            name='single_storage_backend',
        ),
        Index(
            'ix_blob_expires_at',
            'expires_at',
            postgresql_where=text('expires_at IS NOT NULL'),
        ),
    )

    sha256: Mapped[str]
    mime: Mapped[str]
    size_bytes: Mapped[Annotated[int, mapped_column(BigInteger())]]
    data: Mapped[Annotated[bytes | None, mapped_column(default=None)]]
    storage_key: Mapped[Annotated[str | None, mapped_column(default=None)]]
    kind: Mapped[str]
    filename: Mapped[Annotated[str | None, mapped_column(default=None)]]
    expires_at: Mapped[
        Annotated[datetime | None, mapped_column(Timestamp(), default=None)]
    ]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]


# NOTE: blobs are shared by content, so who may fetch one cannot live on the row itself
class BlobGrantRecord(AppRecord):
    __tablename__ = 'blob_grant'
    __table_args__ = (
        UniqueConstraint('blob_id', 'owner'),
        Index('ix_blob_grant_owner', 'owner'),
    )

    blob_id: Mapped[
        Annotated[
            UUID,
            mapped_column(
                ForeignKey(BlobRecord.id, ondelete='CASCADE'),
            ),
        ]
    ]
    owner: Mapped[str]
    filename: Mapped[Annotated[str | None, mapped_column(default=None)]]
    created_at: Mapped[Annotated[datetime, mapped_column(server_default=func.now())]]
