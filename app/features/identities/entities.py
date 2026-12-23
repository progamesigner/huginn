from collections.abc import Mapping
from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import ConfigDict, Field, JsonValue, model_validator

from app.core.localization import LocaleSetting, TimeZoneSetting
from app.core.schema import AppEntity, AppValue


class IdentitySettingsPatch(AppValue):
    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')

    display_name: Annotated[str | None, Field(min_length=1, max_length=128)] = None
    locale: LocaleSetting | None = None
    time_zone: TimeZoneSetting | None = None

    @model_validator(mode='after')
    def valid_update(self) -> IdentitySettingsPatch:
        if not self.model_fields_set:
            raise ValueError('provide at least one identity setting')
        if 'display_name' in self.model_fields_set and (
            self.display_name is None or not self.display_name.strip()
        ):
            raise ValueError('display_name must not be empty or null')
        return self


class User(AppEntity):
    id: Annotated[UUID, Field()]
    handle: Annotated[str, Field()]
    display_name: Annotated[str, Field()]
    locale: str | None = None
    time_zone: str | None = None
    memory_scope: Annotated[str | None, Field()] = None
    bindings: Annotated[tuple[tuple[str, str, str], ...], Field()] = ()
    exclusive_bindings: Annotated[tuple[tuple[str, str], ...], Field()] = ()
    created_at: Annotated[datetime | None, Field()] = None
    updated_at: Annotated[datetime | None, Field()] = None


class ExternalIdentity(AppEntity):
    id: Annotated[UUID, Field()]
    user_id: Annotated[UUID, Field()]
    provider: Annotated[str, Field()]
    realm: Annotated[str, Field()]
    external_user_id: Annotated[str, Field()]
    profile: Annotated[Mapping[str, JsonValue], Field()] = Field(default_factory=dict)
    linked_at: Annotated[datetime | None, Field()] = None
    updated_at: Annotated[datetime | None, Field()] = None


class IdentityAuditEvent(AppEntity):
    id: Annotated[UUID, Field()]
    event_type: Annotated[str, Field()]
    provider: Annotated[str, Field()]
    realm: Annotated[str, Field()]
    user_id: Annotated[UUID | None, Field()] = None
    external_identity_id: Annotated[UUID | None, Field()] = None
    metadata: Annotated[Mapping[str, JsonValue], Field()] = Field(default_factory=dict)
    occurred_at: Annotated[datetime | None, Field()] = None


class IdentityBinding(AppValue):
    handle: Annotated[str, Field()]
    service: Annotated[str, Field()]
    scope_key: Annotated[str, Field()]
    scope_value: Annotated[str, Field()]
    is_exclusive: Annotated[bool, Field()]
    approved_by: Annotated[str, Field()]


class IdentityLinkInvite(AppEntity):
    id: Annotated[UUID, Field()]
    user_id: Annotated[UUID | None, Field()]
    kind: Annotated[str, Field()] = 'link'
    reserved_handle: Annotated[str | None, Field()] = None
    pending_external_user_id: Annotated[str | None, Field()] = None
    provider: Annotated[str, Field()]
    realm: Annotated[str, Field()]
    expires_at: Annotated[datetime, Field()]
    created_by: Annotated[str, Field()]
    consumed_at: Annotated[datetime | None, Field()] = None
    revoked_at: Annotated[datetime | None, Field()] = None
    memory_scope: Annotated[str | None, Field()] = None
    bindings: Annotated[tuple[tuple[str, str, str], ...], Field()] = ()
    created_at: Annotated[datetime | None, Field()] = None


class LinkedPrincipal(AppValue):
    user_id: Annotated[UUID, Field()]
    external_identity_id: Annotated[UUID, Field()]
    handle: Annotated[str, Field()]
    memory_scope: Annotated[str | None, Field()] = None
    bindings: Annotated[tuple[tuple[str, str, str], ...], Field()] = ()
    exclusive_bindings: Annotated[tuple[tuple[str, str], ...], Field()] = ()
    display_name: Annotated[str | None, Field()] = None
    locale: str | None = None
    time_zone: str | None = None

    @property
    def stable_key(self) -> str:
        return f'user:{self.user_id}'


class AnonymousPrincipal(AppValue):
    provider: Annotated[str, Field()]
    realm: Annotated[str, Field()]
    external_user_id: Annotated[str, Field()]

    @property
    def stable_key(self) -> str:
        parts = (self.provider, self.realm, self.external_user_id)
        encoded = ':'.join(f'{len(part)}:{part}' for part in parts)
        return f'anonymous:{encoded}'


type Principal = LinkedPrincipal | AnonymousPrincipal


class IssuedIdentityLinkInvite(AppValue):
    invite_id: Annotated[UUID | None, Field()] = None
    token: Annotated[str, Field(repr=False)]
    short_code: Annotated[str, Field(repr=False)]
    expires_at: Annotated[datetime, Field()]
