from typing import Literal
from uuid import UUID

from sqlalchemy import Integer, Text, column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import NO_CLAIM, RunClaim
from app.core.exceptions import RunCancelledError
from lib.database import GUID, Timestamp

_RUN = table(
    'agent_run',
    column('id', GUID()),
    column('runtime_kind', Text()),
    column('status', Text()),
    column('attempt_count', Integer()),
    column('finished_at', Timestamp()),
    schema='public',
)


async def check_claim(
    session: AsyncSession,
    run: UUID | None,
    claim: RunClaim | None,
    purpose: Literal['write', 'result', 'work'],
) -> None:
    """Refuse a write of a run that was stopped or that another worker took over.

    `write` is a tool call or an answer, `result` what a call already begun came to, and
    `work` something new that outlives the turn. A run always comes with the claim that
    writes for it, or with NO_CLAIM where none can. Lock the chat and conversation first.
    """
    if run is None:
        return
    if claim is None:
        raise ValueError('A write for a run has to name its claim')
    # NOTE: a stop locks the same row, so it comes wholly before or after this transaction
    row = (
        await session.execute(
            select(
                _RUN.c.runtime_kind,
                _RUN.c.status,
                _RUN.c.attempt_count,
                _RUN.c.finished_at,
            )
            .where(_RUN.c.id == run)
            .with_for_update(key_share=True),
        )
    ).one_or_none()
    if row is not None and claim in (NO_CLAIM, row.attempt_count):
        match purpose:
            case 'write':
                held = row.status == 'running'
            case 'result':
                held = row.finished_at is None and row.status != 'queued'
            case 'work':
                # NOTE: an approval may carry out a call of a runner's run that waits or ended
                held = row.status != 'cancelled' and (
                    row.runtime_kind == 'runner'
                    or row.status not in {'queued', 'failed'}
                )
        if held:
            return
    raise RunCancelledError(f'run {run} was stopped')
