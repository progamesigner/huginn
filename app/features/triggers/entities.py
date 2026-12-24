from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import Field

from app.contracts.runs import RunClaim
from app.core.schema import AppValue


class CallbackSpec(AppValue):
    agent: Annotated[str, Field()]
    channel: Annotated[str, Field()]
    chat: Annotated[str, Field()]
    thread_key: Annotated[str, Field()] = ''
    account: Annotated[UUID | None, Field()] = None
    # NOTE: the run that asks for it, which must not have been stopped
    run: Annotated[UUID | None, Field()] = None
    run_claim: Annotated[RunClaim | None, Field()] = None
    note: Annotated[str | None, Field()] = None
    max_uses: Annotated[int, Field(ge=1)] = 1
    expires_at: Annotated[datetime, Field()]
    denied_tools: Annotated[tuple[str, ...], Field()] = ()
    participants: Annotated[tuple[str, ...], Field()] = ()


class IssuedCallback(AppValue):
    id: Annotated[UUID, Field()]
    token: Annotated[str, Field()]
    path: Annotated[str, Field()]
    expires_at: Annotated[datetime, Field()]
    max_uses: Annotated[int, Field()]
