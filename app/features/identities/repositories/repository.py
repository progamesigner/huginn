from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import delete, select, text, type_coerce, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.identities.entities import (
    ExternalIdentity,
    IdentityAuditEvent,
    IdentityBinding,
    IdentityLinkInvite,
    IdentitySettingsPatch,
    LinkedPrincipal,
    User,
)
from app.features.identities.exceptions import IdentitySettingsError
from app.features.identities.sources.sqlalchemy import (
    ExternalIdentityRecord,
    IdentityAuditEventRecord,
    IdentityBindingRecord,
    IdentityInviteBindingRecord,
    IdentityLinkInviteRecord,
    UserRecord,
)
from app.features.identities.validation import normalize_handle, validate_scope
from lib.guid import GUIDContract
from lib.temporal import ClockContract

_MUNINN_SERVICE = 'muninn'
_MUNINN_KEY = 'user'


def _muninn_scope(bindings: Sequence[tuple[str, str, str]]) -> str | None:
    for service, key, value in bindings:
        if service == _MUNINN_SERVICE and key == _MUNINN_KEY:
            return value
    return None


def _to_user(
    record: UserRecord,
    bindings: tuple[tuple[str, str, str], ...] = (),
) -> User:
    return User(
        id=record.id,
        handle=record.handle,
        display_name=record.display_name,
        locale=record.locale,
        time_zone=record.time_zone,
        memory_scope=_muninn_scope(bindings),
        bindings=bindings,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _to_external(record: ExternalIdentityRecord) -> ExternalIdentity:
    return ExternalIdentity(
        id=record.id,
        user_id=record.account_id,
        provider=record.provider,
        realm=record.realm,
        external_user_id=record.external_user_id,
        profile=cast(Mapping[str, JsonValue], record.profile),
        linked_at=record.linked_at,
        updated_at=record.updated_at,
    )


def _to_audit(record: IdentityAuditEventRecord) -> IdentityAuditEvent:
    return IdentityAuditEvent(
        id=record.id,
        event_type=record.event_type,
        provider=record.provider,
        realm=record.realm,
        user_id=record.account_id,
        external_identity_id=record.identity_link_id,
        metadata=cast(Mapping[str, JsonValue], record.metadata_),
        occurred_at=record.occurred_at,
    )


def _to_invite(
    record: IdentityLinkInviteRecord,
    memory_scope: str | None = None,
) -> IdentityLinkInvite:
    return IdentityLinkInvite(
        id=record.id,
        user_id=record.account_id,
        kind=record.kind,
        memory_scope=memory_scope,
        reserved_handle=record.reserved_handle,
        pending_external_user_id=record.pending_external_user_id,
        provider=record.provider,
        realm=record.realm,
        expires_at=record.expires_at,
        created_by=record.created_by,
        consumed_at=record.consumed_at,
        revoked_at=record.revoked_at,
        created_at=record.created_at,
    )


class IdentityRepository:
    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        clock: ClockContract,
    ) -> None:
        self.session = session
        self.guid = guid
        self.clock = clock

    async def namespace_lock(self) -> None:
        await self.session.execute(text('SELECT pg_advisory_xact_lock(726451201)'))

    async def namespace_taken(self, value: str) -> bool:
        handle_hit = (
            await self.session.execute(
                select(UserRecord.id).where(UserRecord.handle == value),
            )
        ).first()
        if handle_hit is not None:
            return True
        binding_hit = (
            await self.session.execute(
                select(IdentityBindingRecord.id).where(
                    IdentityBindingRecord.service == _MUNINN_SERVICE,
                    IdentityBindingRecord.scope_key == _MUNINN_KEY,
                    IdentityBindingRecord.scope_value == value,
                ),
            )
        ).first()
        return binding_hit is not None

    async def namespace_reserved(
        self,
        values: set[str],
        *,
        registration_invite_id: UUID | None = None,
    ) -> bool:
        pending = (
            select(IdentityLinkInviteRecord.id)
            .join(
                IdentityInviteBindingRecord,
                IdentityInviteBindingRecord.invite_id == IdentityLinkInviteRecord.id,
            )
            .where(
                IdentityInviteBindingRecord.service == _MUNINN_SERVICE,
                IdentityInviteBindingRecord.scope_key == _MUNINN_KEY,
                IdentityInviteBindingRecord.scope_value.in_(values),
                IdentityLinkInviteRecord.consumed_at.is_(None),
                IdentityLinkInviteRecord.revoked_at.is_(None),
                IdentityLinkInviteRecord.expires_at > self.clock.now(),
            )
        )
        if registration_invite_id is not None:
            pending = pending.where(
                IdentityLinkInviteRecord.id != registration_invite_id,
            )
        return (await self.session.execute(pending)).first() is not None

    async def list_bindings(
        self,
        account_id: UUID,
    ) -> tuple[tuple[str, str, str], ...]:
        rows = (
            await self.session.execute(
                select(
                    IdentityBindingRecord.service,
                    IdentityBindingRecord.scope_key,
                    IdentityBindingRecord.scope_value,
                )
                .where(IdentityBindingRecord.account_id == account_id)
                .order_by(
                    IdentityBindingRecord.service,
                    IdentityBindingRecord.scope_key,
                ),
            )
        ).all()
        return tuple(
            (str(row.service), str(row.scope_key), str(row.scope_value)) for row in rows
        )

    async def _owned(
        self,
        account_id: UUID,
    ) -> tuple[tuple[tuple[str, str, str], ...], tuple[tuple[str, str], ...]]:
        """Bindings and which are exclusive, from one query so they cannot disagree."""
        rows = (
            await self.session.execute(
                select(
                    IdentityBindingRecord.service,
                    IdentityBindingRecord.scope_key,
                    IdentityBindingRecord.scope_value,
                    IdentityBindingRecord.is_exclusive,
                )
                .where(IdentityBindingRecord.account_id == account_id)
                .order_by(
                    IdentityBindingRecord.service,
                    IdentityBindingRecord.scope_key,
                ),
            )
        ).all()
        return (
            tuple(
                (str(row.service), str(row.scope_key), str(row.scope_value))
                for row in rows
            ),
            tuple(
                (str(row.service), str(row.scope_key))
                for row in rows
                if row.is_exclusive
            ),
        )

    async def _user(self, record: UserRecord) -> User:
        bindings, exclusive = await self._owned(record.id)
        user = _to_user(record, bindings)
        return user.model_copy(update={'exclusive_bindings': exclusive})

    async def set_binding(
        self,
        account_id: UUID,
        service: str,
        scope_key: str,
        scope_value: str,
        *,
        is_exclusive: bool = True,
        approved_by: str = 'operator',
    ) -> None:
        now = self.clock.now()
        stmt = (
            insert(IdentityBindingRecord)
            .values(
                id=self.guid.generate(),
                account_id=account_id,
                service=service,
                scope_key=scope_key,
                scope_value=scope_value,
                is_exclusive=is_exclusive,
                approved_by=approved_by,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[
                    IdentityBindingRecord.account_id,
                    IdentityBindingRecord.service,
                    IdentityBindingRecord.scope_key,
                ],
                set_={
                    'scope_value': scope_value,
                    'is_exclusive': is_exclusive,
                    'approved_by': approved_by,
                    'updated_at': now,
                },
            )
        )
        await self.session.execute(stmt)
        await self.session.flush()

    async def bindings(
        self,
        account_id: UUID | None = None,
        service: str | None = None,
    ) -> tuple[IdentityBinding, ...]:
        query = select(UserRecord.handle, IdentityBindingRecord).join(
            UserRecord,
            UserRecord.id == IdentityBindingRecord.account_id,
        )
        if account_id is not None:
            query = query.where(IdentityBindingRecord.account_id == account_id)
        if service is not None:
            query = query.where(IdentityBindingRecord.service == service)
        rows = await self.session.execute(
            query.order_by(
                UserRecord.handle,
                IdentityBindingRecord.service,
                IdentityBindingRecord.scope_key,
            ),
        )
        return tuple(
            IdentityBinding(
                handle=handle,
                service=record.service,
                scope_key=record.scope_key,
                scope_value=record.scope_value,
                is_exclusive=record.is_exclusive,
                approved_by=record.approved_by,
            )
            for handle, record in rows.tuples()
        )

    async def binding_holders(
        self,
        service: str,
        scope_key: str,
        scope_value: str,
    ) -> tuple[tuple[UUID, bool], ...]:
        rows = await self.session.execute(
            select(
                IdentityBindingRecord.account_id,
                IdentityBindingRecord.is_exclusive,
            ).where(
                IdentityBindingRecord.service == service,
                IdentityBindingRecord.scope_key == scope_key,
                IdentityBindingRecord.scope_value == scope_value,
            ),
        )
        return tuple((account, exclusive) for account, exclusive in rows.tuples())

    async def remove_binding(
        self,
        account_id: UUID,
        service: str,
        scope_key: str,
    ) -> str | None:
        removed = await self.session.scalar(
            delete(IdentityBindingRecord)
            .where(
                IdentityBindingRecord.account_id == account_id,
                IdentityBindingRecord.service == service,
                IdentityBindingRecord.scope_key == scope_key,
            )
            .returning(IdentityBindingRecord.scope_value),
        )
        await self.session.flush()
        return removed

    async def _invite_muninn_scope(self, invite_id: UUID) -> str | None:
        return (
            await self.session.execute(
                select(IdentityInviteBindingRecord.scope_value).where(
                    IdentityInviteBindingRecord.invite_id == invite_id,
                    IdentityInviteBindingRecord.service == _MUNINN_SERVICE,
                    IdentityInviteBindingRecord.scope_key == _MUNINN_KEY,
                ),
            )
        ).scalar_one_or_none()

    async def create_user(
        self,
        handle: str,
        display_name: str,
        *,
        memory_scope: str | None = None,
        registration_invite_id: UUID | None = None,
        approved_by: str = 'operator',
    ) -> User:
        normalized = normalize_handle(handle)
        scope = validate_scope(memory_scope or normalized)
        await self.namespace_lock()
        if await self.namespace_taken(scope) or await self.namespace_taken(normalized):
            raise ValueError('handle or memory scope is already owned')
        if await self.namespace_reserved(
            {scope, normalized},
            registration_invite_id=registration_invite_id,
        ):
            raise ValueError('handle or memory scope is reserved by an invitation')
        now = self.clock.now()
        record = UserRecord(
            id=self.guid.generate(),
            handle=normalized,
            display_name=display_name,
            created_at=now,
            updated_at=now,
        )
        self.session.add(record)
        await self.session.flush()
        await self.set_binding(
            record.id,
            _MUNINN_SERVICE,
            _MUNINN_KEY,
            scope,
            is_exclusive=True,
            approved_by=approved_by,
        )
        return await self._user(record)

    async def find_user(self, handle: str) -> User | None:
        query = select(UserRecord).where(UserRecord.handle == handle.strip().lower())
        record = (await self.session.execute(query)).scalar_one_or_none()
        if record is None:
            return None
        return await self._user(record)

    async def find_user_by_id(self, id: UUID) -> User | None:
        record = await self.session.get(UserRecord, id)
        if record is None:
            return None
        return await self._user(record)

    async def find_linked(
        self,
        provider: str,
        realm: str,
        external_user_id: str,
    ) -> LinkedPrincipal | None:
        query = (
            select(
                ExternalIdentityRecord.account_id,
                ExternalIdentityRecord.id,
                UserRecord.handle,
                UserRecord.display_name,
                UserRecord.locale,
                UserRecord.time_zone,
            )
            .join(UserRecord, UserRecord.id == ExternalIdentityRecord.account_id)
            .where(
                ExternalIdentityRecord.provider == provider,
                ExternalIdentityRecord.realm == realm,
                ExternalIdentityRecord.external_user_id == external_user_id,
            )
        )
        row = (await self.session.execute(query)).one_or_none()
        if row is None:
            return None
        bindings, exclusive = await self._owned(row.account_id)
        return LinkedPrincipal(
            user_id=row.account_id,
            external_identity_id=row.id,
            handle=row.handle,
            memory_scope=_muninn_scope(bindings),
            bindings=bindings,
            exclusive_bindings=exclusive,
            display_name=row.display_name,
            locale=row.locale,
            time_zone=row.time_zone,
        )

    async def observe_language(
        self,
        provider: str,
        realm: str,
        external: str,
        language_code: str,
    ) -> None:
        link = await self.find_external(provider, realm, external)
        if (
            link is None
            or not language_code
            or link.profile.get('language_code') == language_code
        ):
            return
        await self.session.execute(
            update(ExternalIdentityRecord)
            .where(
                ExternalIdentityRecord.id == link.id,
                ExternalIdentityRecord.profile['language_code']
                .as_string()
                .is_distinct_from(language_code),
            )
            .values(
                profile=type_coerce(ExternalIdentityRecord.profile, JSONB).op('||')(
                    {'language_code': language_code},
                ),
                updated_at=self.clock.now(),
            ),
        )

    async def find_external(
        self,
        provider: str,
        realm: str,
        external_user_id: str,
    ) -> ExternalIdentity | None:
        query = select(ExternalIdentityRecord).where(
            ExternalIdentityRecord.provider == provider,
            ExternalIdentityRecord.realm == realm,
            ExternalIdentityRecord.external_user_id == external_user_id,
        )
        record = (await self.session.execute(query)).scalar_one_or_none()
        return _to_external(record) if record else None

    async def list_external(self, user_id: UUID) -> tuple[ExternalIdentity, ...]:
        query = (
            select(ExternalIdentityRecord)
            .where(ExternalIdentityRecord.account_id == user_id)
            .order_by(
                ExternalIdentityRecord.provider,
                ExternalIdentityRecord.realm,
                ExternalIdentityRecord.external_user_id,
            )
        )
        records = (await self.session.execute(query)).scalars().all()
        return tuple(_to_external(record) for record in records)

    async def link(
        self,
        user_id: UUID,
        provider: str,
        realm: str,
        external_user_id: str,
        profile: Mapping[str, JsonValue] | None = None,
    ) -> ExternalIdentity:
        record = ExternalIdentityRecord(
            id=self.guid.generate(),
            account_id=user_id,
            provider=provider,
            realm=realm,
            external_user_id=external_user_id,
            profile=dict(profile or {}),
        )
        self.session.add(record)
        await self.session.flush()
        return _to_external(record)

    async def unlink(self, identity_id: UUID) -> bool:
        record = await self.session.get(ExternalIdentityRecord, identity_id)
        if record is None:
            return False
        await self.session.delete(record)
        await self.session.flush()
        return True

    async def record_audit(
        self,
        event_type: str,
        provider: str,
        realm: str,
        *,
        user_id: UUID | None = None,
        external_identity_id: UUID | None = None,
        metadata: Mapping[str, JsonValue] | None = None,
    ) -> IdentityAuditEvent:
        record = IdentityAuditEventRecord(
            id=self.guid.generate(),
            event_type=event_type,
            provider=provider,
            realm=realm,
            account_id=user_id,
            identity_link_id=external_identity_id,
            metadata_=dict(metadata or {}),
        )
        self.session.add(record)
        await self.session.flush()
        return _to_audit(record)

    async def issue_invite(
        self,
        user_id: UUID,
        provider: str,
        realm: str,
        token_digest: bytes,
        expires_at: datetime,
        created_by: str,
    ) -> IdentityLinkInvite:
        record = IdentityLinkInviteRecord(
            id=self.guid.generate(),
            account_id=user_id,
            provider=provider,
            realm=realm,
            token_digest=token_digest,
            expires_at=expires_at,
            created_by=created_by,
        )
        self.session.add(record)
        await self.session.flush()
        return _to_invite(record)

    async def lock_invite(self, token_digest: bytes) -> IdentityLinkInvite | None:
        query = (
            select(IdentityLinkInviteRecord)
            .where(IdentityLinkInviteRecord.token_digest == token_digest)
            .with_for_update(key_share=True)
        )
        record = (await self.session.execute(query)).scalar_one_or_none()
        if record is None:
            return None
        return _to_invite(record, await self._invite_muninn_scope(record.id))

    async def lock_invite_by_id(self, invite_id: UUID) -> IdentityLinkInvite | None:
        query = (
            select(IdentityLinkInviteRecord)
            .where(IdentityLinkInviteRecord.id == invite_id)
            .with_for_update(key_share=True)
        )
        record = (await self.session.execute(query)).scalar_one_or_none()
        if record is None:
            return None
        return _to_invite(record, await self._invite_muninn_scope(record.id))

    async def consume_invite(
        self,
        invite_id: UUID,
        consumed_at: datetime,
    ) -> IdentityLinkInvite | None:
        record = await self.session.get(IdentityLinkInviteRecord, invite_id)
        if record is None:
            return None
        record.consumed_at = consumed_at
        await self.session.flush()
        return _to_invite(record, await self._invite_muninn_scope(record.id))

    async def revoke_invite(
        self,
        invite_id: UUID,
        revoked_at: datetime,
    ) -> IdentityLinkInvite | None:
        record = await self.session.get(IdentityLinkInviteRecord, invite_id)
        if record is None:
            return None
        record.revoked_at = revoked_at
        await self.session.flush()
        return _to_invite(record, await self._invite_muninn_scope(record.id))

    async def stage_registration(self, invite_id: UUID, external: str) -> None:
        record = await self.session.get(IdentityLinkInviteRecord, invite_id)
        if record is None:
            raise LookupError('identity transaction lost its record')
        record.pending_external_user_id = external
        await self.session.flush()

    async def pending_registration(
        self,
        provider: str,
        realm: str,
        external: str,
    ) -> IdentityLinkInvite | None:
        query = (
            select(IdentityLinkInviteRecord)
            .where(
                IdentityLinkInviteRecord.provider == provider,
                IdentityLinkInviteRecord.realm == realm,
                IdentityLinkInviteRecord.pending_external_user_id == external,
                IdentityLinkInviteRecord.account_id.is_(None),
                IdentityLinkInviteRecord.revoked_at.is_(None),
                IdentityLinkInviteRecord.expires_at > self.clock.now(),
            )
            .order_by(IdentityLinkInviteRecord.created_at.desc())
            .with_for_update(key_share=True)
        )
        record = (await self.session.execute(query)).scalars().first()
        if record is None:
            return None
        return _to_invite(record, await self._invite_muninn_scope(record.id))

    async def update_settings(
        self,
        provider: str,
        realm: str,
        external: str,
        settings: IdentitySettingsPatch,
    ) -> LinkedPrincipal:
        query = (
            select(UserRecord)
            .join(
                ExternalIdentityRecord,
                ExternalIdentityRecord.account_id == UserRecord.id,
            )
            .where(
                ExternalIdentityRecord.provider == provider,
                ExternalIdentityRecord.realm == realm,
                ExternalIdentityRecord.external_user_id == external,
            )
            .with_for_update(of=[UserRecord, ExternalIdentityRecord], key_share=True)
        )
        record = (await self.session.execute(query)).scalar_one_or_none()
        if record is None:
            raise IdentitySettingsError('unlinked')
        for key, value in settings.model_dump(exclude_unset=True).items():
            setattr(record, key, value.strip() if key == 'display_name' else value)
        record.updated_at = self.clock.now()
        await self.session.flush()
        principal = await self.find_linked(provider, realm, external)
        if principal is None:
            raise LookupError('identity transaction lost its record')
        return principal

    async def update_display_name(self, user_id: UUID, name: str) -> None:
        if not name.strip() or len(name) > 128:
            raise ValueError('display name must contain 1 to 128 characters')
        record = await self.session.get(UserRecord, user_id)
        if record is None:
            raise LookupError('user not found')
        record.display_name = name.strip()
        record.updated_at = self.clock.now()
        await self.session.flush()
