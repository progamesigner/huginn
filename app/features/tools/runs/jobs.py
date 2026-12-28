import asyncio

from app.contracts.runs import QueuedTurn, RunOrigin
from app.features.agents.contracts import TurnServiceContract
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.tools.schedules.runner import _request, _ScheduleReply


async def answer_job(
    turn: QueuedTurn,
    turns: TurnServiceContract,
    identities: IdentityResolutionServiceContract,
) -> None:
    origin, exclusive = await IdentityResolutionServiceContract.reload(
        identities,
        RunOrigin.model_validate(turn.origin, strict=False),
    )
    # A child transcript keeps the prompt and partial answers out of the chat's outbox.
    request = _request(
        origin.agent,
        'job',
        str(turn.claim.run),
        turn.prompt,
        origin.model_copy(
            update={'run_id': None, 'conversation_id': None, 'thread_key': ''},
        ),
        exclusive,
    ).model_copy(update={'parent': turn.claim, 'background': True})
    timeout = turn.payload.get('timeout_s') if isinstance(turn.payload, dict) else None
    async with asyncio.timeout(timeout if isinstance(timeout, int) else None):
        await turns.handle(request, _ScheduleReply())
