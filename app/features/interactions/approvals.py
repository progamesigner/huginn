import hashlib
import json
import secrets
from typing import cast, override
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import ColumnElement, Exists, exists, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql import type_coerce

from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .contracts import ApprovalServiceContract
from .sources.sqlalchemy import InteractionApprovalRecord, InteractionRecord


def payload_digest(payload: dict[str, JsonValue]) -> bytes:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(',', ':'),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode()).digest()


class ApprovalService(ApprovalServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        clock: ClockContract,
        guid: GUIDContract,
    ) -> None:
        self.database = database
        self.clock = clock
        self.guid = guid

    async def issue(
        self,
        interaction_id: UUID,
        approver_account_id: UUID,
        payload: dict[str, JsonValue],
    ) -> str | None:
        try:
            digest = payload_digest(payload)
        except ValueError:
            return None
        async with self.database.transaction() as session:
            interaction = await self._lock_proposal(
                session,
                interaction_id,
                approver_account_id,
                payload,
                digest,
            )
            if interaction is None:
                return None
            if await session.scalar(
                select(
                    exists().where(
                        InteractionApprovalRecord.interaction_id == interaction_id,
                    ),
                ),
            ):
                return None
            now = self.clock.now()
            if interaction.expires_at <= now:
                return None
            token = secrets.token_urlsafe(32)
            session.add(
                InteractionApprovalRecord(
                    id=self.guid.generate(),
                    interaction_id=interaction_id,
                    approver_account_id=approver_account_id,
                    payload_digest=digest,
                    token_hash=hashlib.sha256(token.encode()).digest(),
                    expires_at=interaction.expires_at,
                    created_at=now,
                ),
            )
        return token

    async def consume(
        self,
        interaction_id: UUID,
        approver_account_id: UUID,
        payload: dict[str, JsonValue],
        token: str,
    ) -> bool:
        try:
            digest = payload_digest(payload)
            token_hash = hashlib.sha256(token.encode()).digest()
        except ValueError:
            return False
        async with self.database.transaction() as session:
            interaction = await self._lock_proposal(
                session,
                interaction_id,
                approver_account_id,
                payload,
                digest,
            )
            if interaction is None:
                return False
            approval = await session.scalar(
                select(InteractionApprovalRecord)
                .where(
                    InteractionApprovalRecord.interaction_id == interaction_id,
                    InteractionApprovalRecord.approver_account_id
                    == approver_account_id,
                    InteractionApprovalRecord.payload_digest == digest,
                    InteractionApprovalRecord.token_hash == token_hash,
                    InteractionApprovalRecord.consumed_at.is_(None),
                )
                .with_for_update(key_share=True),
            )
            now = self.clock.now()
            if (
                approval is None
                or min(interaction.expires_at, approval.expires_at) <= now
            ):
                return False
            approval.consumed_at = now
            interaction.consumed_at = now
            interaction.updated_at = now
            interaction.status = 'consumed'
        return True

    @override
    async def claim(self, account: UUID, payload: dict[str, JsonValue]) -> bool:
        digest = payload_digest(payload)
        async with self.database.transaction() as session:
            candidates = await session.scalars(
                select(InteractionRecord.id)
                .where(
                    *self._tool_call(account, payload, digest),
                    InteractionRecord.status.in_(('resolved', 'consumed')),
                    InteractionRecord.resolved_by_account_id == account,
                    InteractionRecord.expires_at > self.clock.now(),
                    ~spent(InteractionRecord.id),
                )
                .order_by(InteractionRecord.resolved_at, InteractionRecord.id),
            )
            for identifier in candidates.all():
                interaction = await session.scalar(
                    select(InteractionRecord)
                    .where(InteractionRecord.id == identifier)
                    .with_for_update(key_share=True),
                )
                # NOTE: the wait for the lock may have outlasted the approval
                now = self.clock.now()
                # NOTE: asked again under the lock; a rival may have spent it meanwhile
                if (
                    interaction is None
                    or interaction.status not in {'resolved', 'consumed'}
                    or interaction.expires_at <= now
                    or not _approved(interaction.response)
                    or await session.scalar(select(spent(identifier)))
                ):
                    continue
                session.add(
                    InteractionApprovalRecord(
                        id=self.guid.generate(),
                        interaction_id=identifier,
                        approver_account_id=account,
                        payload_digest=digest,
                        token_hash=hashlib.sha256(secrets.token_bytes(32)).digest(),
                        expires_at=interaction.expires_at,
                        consumed_at=now,
                        created_at=now,
                    ),
                )
                return True
        return False

    @override
    async def waiting(self, account: UUID, payload: dict[str, JsonValue]) -> bool:
        async with self.database.session() as session:
            return bool(
                await session.scalar(
                    select(
                        exists().where(
                            *self._tool_call(account, payload, payload_digest(payload)),
                            InteractionRecord.status == 'pending',
                            InteractionRecord.expires_at > self.clock.now(),
                        ),
                    ),
                ),
            )

    @override
    async def opened(self, run: UUID) -> bool:
        options = type_coerce(InteractionRecord.options, JSONB)
        async with self.database.session() as session:
            return bool(
                await session.scalar(
                    select(
                        exists().where(
                            InteractionRecord.agent_run_id == run,
                            InteractionRecord.status == 'pending',
                            InteractionRecord.expires_at > self.clock.now(),
                            options['tool_call'].as_boolean().is_(True),
                        ),
                    ),
                ),
            )

    @override
    async def discard(self, account: UUID, payload: dict[str, JsonValue]) -> None:
        async with self.database.transaction() as session:
            await session.execute(
                update(InteractionRecord)
                .where(
                    *self._tool_call(account, payload, payload_digest(payload)),
                    InteractionRecord.status == 'pending',
                )
                .values(status='cancelled', updated_at=self.clock.now()),
            )

    def _tool_call(
        self,
        account: UUID,
        payload: dict[str, JsonValue],
        digest: bytes,
    ) -> tuple[ColumnElement[bool], ...]:
        options = type_coerce(InteractionRecord.options, JSONB)
        return (
            InteractionRecord.kind == 'propose_action',
            InteractionRecord.account_id == account,
            InteractionRecord.payload_digest == digest,
            InteractionRecord.action_payload == payload,
            cast('ColumnElement[bool]', options['tool_call'].as_boolean().is_(True)),
        )

    async def _lock_proposal(
        self,
        session: AsyncSession,
        interaction_id: UUID,
        approver_account_id: UUID,
        payload: dict[str, JsonValue],
        digest: bytes,
    ) -> InteractionRecord | None:
        # The interaction lock serializes issuance and consumption for this proposal.
        interaction = await session.scalar(
            select(InteractionRecord)
            .where(
                InteractionRecord.id == interaction_id,
                InteractionRecord.kind == 'propose_action',
                InteractionRecord.status == 'resolved',
                InteractionRecord.consumed_at.is_(None),
                InteractionRecord.account_id == approver_account_id,
                InteractionRecord.resolved_by_account_id == approver_account_id,
                InteractionRecord.action_payload == payload,
                InteractionRecord.payload_digest == digest,
            )
            .with_for_update(key_share=True),
        )
        if interaction is None:
            return None
        return interaction if _approved(interaction.response) else None


def _approved(response: JsonValue) -> bool:
    return (
        isinstance(response, dict)
        and response.get('via') == 'button'
        and type(response.get('index')) is int
        and response.get('index') == 0
        and response.get('value') == 'approve'
    )


def spent(interaction: UUID | InstrumentedAttribute[UUID]) -> Exists:
    return exists().where(InteractionApprovalRecord.interaction_id == interaction)
