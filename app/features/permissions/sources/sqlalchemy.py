from datetime import datetime
from typing import Annotated

from pydantic import JsonValue
from sqlalchemy import CheckConstraint, Index
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.records import AppRecord
from lib.database import Timestamp


class ConfigDocumentRecord(AppRecord):
    """The last valid document at one path of one library; no value means removed."""

    __tablename__ = 'config_document'
    __table_args__ = (
        Index(
            'ix_config_document_key',
            'source',
            'kind',
            'path',
            'scope',
            unique=True,
        ),
        CheckConstraint('(value IS NULL) = (version IS NULL)', name='value'),
    )

    source: Mapped[str]
    kind: Mapped[str]
    path: Mapped[str]
    # NOTE: a digest, because the scope itself names a person
    scope: Mapped[str]
    value: Mapped[Annotated[JsonValue | None, mapped_column(JSONB(none_as_null=True))]]
    version: Mapped[str | None]
    revision: Mapped[int]
    updated_at: Mapped[Annotated[datetime, mapped_column(Timestamp())]]
