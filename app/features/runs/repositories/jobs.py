from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.notices import Notice
from app.features.conversations.providers import EventDraft, EventRepository
from app.features.notices.providers import notice_body
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.guid import GUIDContract


async def settle_job(
    session: AsyncSession,
    guid: GUIDContract,
    run: AgentRunRecord,
    *,
    answer: str | None,
    acted: bool,
    now: datetime,
) -> None:
    """Publish the isolated result while the worker still holds the terminal claim."""
    if run.status == 'succeeded':
        run.output = {'text': answer or ''}
        if run.notify_policy != 'finish':
            return
        event = EventDraft(
            author='agent',
            agent=run.agent,
            agent_run_id=run.id,
            body={
                'text': answer or '',
                'delivery': {'enabled': True, 'agent': run.agent, 'kind': 'turn_reply'},
            },
        )
    elif run.status == 'failed' and run.notify_policy != 'none':
        label = run.payload.get('kind') if isinstance(run.payload, dict) else None
        reason = (
            (Notice(code=run.error),)
            if run.error in ('turn_timeout', 'turn_exhausted')
            else ()
        )
        notice = Notice(
            code='run_failed_midway' if acted else 'run_failed',
            params={'kind': label if isinstance(label, str) else run.kind},
            lines=reason,
        )
        event = EventDraft(
            kind='notice',
            author='system',
            agent_run_id=run.id,
            body={**notice_body(notice), 'delivery': {'enabled': True}},
        )
    else:
        return
    if run.conversation_id is None:
        raise ValueError('A chat job needs a destination')
    await EventRepository(session, guid, now).append(run.conversation_id, [event])
