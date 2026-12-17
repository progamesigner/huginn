import hashlib
import json
import secrets
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .sources.sqlalchemy import InteractionApprovalRecord, InteractionRecord


def payload_digest(payload: dict[str, JsonValue]) -> bytes:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(',', ':'),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode()).digest()


class ApprovalService:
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
        response = interaction.response
        if (
            not isinstance(response, dict)
            or response.get('via') != 'button'
            or type(response.get('index')) is not int
            or response.get('index') != 0
            or response.get('value') != 'approve'
        ):
            return None
        return interaction
