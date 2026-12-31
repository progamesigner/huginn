import re
from datetime import datetime, timedelta
from math import isfinite
from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue

from app.core.schema import AppEntity, AppValue

# NOTE: with the waits of `retry_delay`, about an hour of failed connections
MAX_ATTEMPTS = 20


class DeliveryPlan(AppValue):
    operation: Literal['message', 'edit', 'delete', 'reaction', 'actions', 'artifact']
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    target_part: int = Field(default=0, ge=0)

    @property
    def timeout_s(self) -> float:
        size = self.payload.get('size')
        if self.operation == 'artifact':
            return 60 + max(0, size if isinstance(size, int) else 0) / (128 * 1024)
        # NOTE: an unanswered send is never resent, so give a slow network time to answer
        return 90 if self.operation == 'message' else 30

    @property
    def lease(self) -> timedelta:
        return timedelta(seconds=self.timeout_s + 30)


class Delivery(AppEntity):
    id: UUID
    event_id: UUID
    part: int
    direction: str
    channel: str
    external_chat_id: str
    external_message_id: str | None
    status: str
    claim_token: UUID | None
    attempts: int
    ambiguous_replays: int
    next_attempt_at: datetime | None
    sent_at: datetime | None
    delivery: dict[str, JsonValue]

    @property
    def plan(self) -> DeliveryPlan:
        return DeliveryPlan.model_validate(
            {
                key: self.delivery[key]
                for key in ('operation', 'payload', 'target_part')
                if key in self.delivery
            },
        )


class DeliveryError(Exception):
    def __init__(
        self,
        code: str,
        *,
        retryable: bool = False,
        ambiguous: bool = False,
        retry_after: float = 0,
    ) -> None:
        self.code = (
            code
            if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', code)
            else 'DeliveryError'
        )
        super().__init__(self.code)
        self.retryable = retryable
        self.ambiguous = ambiguous
        self.retry_after = max(0, retry_after) if isfinite(retry_after) else 0


def retry_delay(
    attempts: int,
    *,
    jitter: float,
    retry_after: float = 0,
) -> timedelta:
    return timedelta(
        seconds=max(retry_after, min(300, 2 ** min(max(0, attempts - 1), 9)))
        + max(0, min(1, jitter)),
    )


class DeliveryReceipt(AppValue):
    status: Literal['pending', 'sent', 'failed']
    external_message_id: str | None = None
