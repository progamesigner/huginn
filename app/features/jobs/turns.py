import json
from collections.abc import Callable
from datetime import timedelta
from typing import override

from app.contracts.jobs import (
    DelegatedTurn,
    DelegatedTurnError,
    JobOrigin,
    TurnDelegateContract,
)
from lib.database import DatabaseContract
from lib.guid import GUIDContract

from .contracts import JobServiceContract
from .entities import JobScope, JobSpec
from .repositories import JobRepository

KIND = 'turn'
# NOTE: a turn nobody claims by then fails, instead of holding the chat for its timeout
CLAIM_WINDOW = timedelta(seconds=60)


class TurnDelegate(TurnDelegateContract):
    """Queues an agent turn for a runner and waits for its answer.

    The runner gets `{prompt, instructions, session}` and reports
    `{text, session}`; the session it reports is handed back on the chat's next turn.
    """

    service: Callable[[], JobServiceContract]
    database: DatabaseContract
    guid: GUIDContract

    def __init__(
        self,
        service: Callable[[], JobServiceContract],
        database: DatabaseContract,
        guid: GUIDContract,
    ) -> None:
        self.service = service
        self.database = database
        self.guid = guid

    @override
    async def run(
        self,
        origin: JobOrigin,
        executor: str,
        prompt: str,
        *,
        instructions: str | None,
        resume: bool,
        timeout_s: int,
    ) -> DelegatedTurn:
        creator = f'agent:{origin.agent}'
        session = None
        if resume:
            async with self.database.session() as transaction:
                session = await JobRepository(transaction, self.guid).last_session(
                    creator,
                    origin.channel,
                    origin.chat,
                    executor,
                )

        # NOTE: the executor comes from the agent's config, not from a model
        scope = JobScope(
            creator=creator,
            executors=None,
            channel=origin.channel,
            chat=origin.chat,
        )
        service = self.service()
        job, _ = await service.create(
            scope,
            JobSpec(
                kind=KIND,
                executors=(executor,),
                payload={
                    'prompt': prompt,
                    'instructions': instructions,
                    'session': session,
                },
                timeout_s=timeout_s,
                max_attempts=1,
                expires_after=min(timedelta(seconds=timeout_s), CLAIM_WINDOW),
                origin=(origin.channel, origin.chat),
                origin_scope=origin,
                # NOTE: the answer is the reply itself; a second message would repeat it
                notify='none',
            ),
        )
        done = (await service.get(scope, job.id, wait=timeout_s)).job
        if done.finished_at is None:
            await service.cancel(scope, job.id)
            return DelegatedTurn(text='', completed=False)
        if done.status == 'succeeded':
            return DelegatedTurn(text=_text(done.output))
        raise DelegatedTurnError(done.error or f'the job ended {done.status}')


def _text(output: object) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, dict) and isinstance(text := output.get('text'), str):
        return text
    return '' if output is None else json.dumps(output, ensure_ascii=False)
