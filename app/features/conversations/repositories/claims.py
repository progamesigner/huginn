from typing import Literal
from uuid import UUID

from sqlalchemy import BigInteger, Integer, Text, and_, column, literal, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import RunClaim
from app.core.exceptions import RunCancelledError
from lib.database import GUID, Timestamp

type Purpose = Literal['read', 'write', 'result', 'work']

_RUN = table(
    'agent_run',
    column('id', GUID()),
    column('runtime_kind', Text()),
    column('status', Text()),
    column('claim', BigInteger()),
    column('parent_run_id', GUID()),
    column('parent_claim', BigInteger()),
    column('finished_at', Timestamp()),
    schema='public',
)


async def check_claim(
    session: AsyncSession,
    claim: RunClaim | None,
    purpose: Purpose,
) -> None:
    """Refuse a write of a run that was stopped or that another worker took over.

    `read` checks a snapshot without locking and must never authorize a write.
    `write` is a tool call or an answer, `result` what a call already begun came to, and
    `work` something new that outlives the turn. A turn the run works inside must still
    be held too. Lock the chat and conversation first.
    """
    if claim is None:
        return
    if not await _held(session, claim.run, claim.number, purpose, above=0):
        raise RunCancelledError(f'run {claim.run} was stopped')


async def enclosing_held(session: AsyncSession, run: UUID) -> bool:
    """Whether the turns the run works inside may still write; locks them, not the run."""
    return await _held(session, run, None, 'write', above=1)


async def _held(
    session: AsyncSession,
    run: UUID,
    number: int | None,
    purpose: Purpose,
    *,
    above: int,
) -> bool:
    chain = (
        select(
            _RUN.c.id,
            literal(number, BigInteger()).label('claim'),
            _RUN.c.parent_run_id,
            _RUN.c.parent_claim,
            literal(0, Integer()).label('level'),
        )
        .where(_RUN.c.id == run)
        .cte('chain', recursive=True)
    )
    chain = chain.union_all(
        select(
            _RUN.c.id,
            chain.c.parent_claim,
            _RUN.c.parent_run_id,
            _RUN.c.parent_claim,
            chain.c.level + 1,
        ).where(
            _RUN.c.id == chain.c.parent_run_id,
            chain.c.parent_claim.is_not(None),
        ),
    )
    query = (
        select(
            chain.c.claim.label('expected'),
            _RUN.c.claim,
            _RUN.c.runtime_kind,
            _RUN.c.status,
            _RUN.c.finished_at,
            _RUN.c.parent_claim,
        )
        .join(chain, and_(_RUN.c.id == chain.c.id, chain.c.level >= above))
        .order_by(chain.c.level.desc())
    )
    if purpose != 'read':
        # NOTE: oldest first, as a stop and a takeover lock them; shared locks starve writers
        query = query.with_for_update(key_share=True, of=_RUN)
    # NOTE: a takeover can rebind the run while this waits for the lock, so it looks again
    for _ in range(1 if purpose == 'read' else 2):
        rows = (await session.execute(query)).all()
        if not rows:
            return above > 0
        # NOTE: a parent that is gone ended long ago
        if rows[0].parent_claim is None and all(
            row.claim == row.expected
            and _writes(row.runtime_kind, row.status, row.finished_at is None, purpose)
            for row in rows
        ):
            return True
    return False


def _writes(kind: str, status: str, unfinished: bool, purpose: Purpose) -> bool:
    match purpose:
        case 'read' | 'write':
            return status == 'running'
        case 'result':
            return unfinished and status != 'queued'
        case 'work':
            # NOTE: an approval may carry out a call of a runner's run that waits or ended
            return status != 'cancelled' and (
                kind == 'runner' or status not in {'queued', 'failed'}
            )
