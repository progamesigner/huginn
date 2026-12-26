from collections.abc import Awaitable, Callable

from app.contracts.channels import InboundCommand, InboundMessage
from app.contracts.notices import Notice
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import LinkedPrincipal
from lib.guid import parse_guid

from .contracts import ScheduleServiceContract
from .entities import RunScope, Schedule, job_title


def _resumed(schedule: Schedule) -> Notice:
    job = job_title(schedule.prompt)
    if schedule.status != 'active' or schedule.next_run is None:
        return Notice(code='command.schedule_over', params={'job': job})
    return Notice(
        code='command.schedule_resumed',
        params={'job': job, 'next_at': schedule.next_run.isoformat()},
    )


def resume_handler(
    schedules: Callable[[], ScheduleServiceContract],
    identities: Callable[[], IdentityResolutionServiceContract],
) -> Callable[[InboundCommand, InboundMessage], Awaitable[Notice]]:
    async def resume(command: InboundCommand, message: InboundMessage) -> Notice:
        args = command.args.strip()
        id = parse_guid(args)
        principal = (
            await identities().resolve(message.kind, message.channel, message.user)
            if message.user
            else None
        )
        resumed = (
            await schedules().resume(
                RunScope(
                    creator=f'chat:{message.channel}',
                    executors=frozenset(),
                    channel=message.channel,
                    chat=message.chat,
                    thread_key=message.thread_key,
                ),
                principal.user_id if isinstance(principal, LinkedPrincipal) else None,
                id,
            )
            if id is not None or not args
            else ()
        )
        if not resumed:
            return Notice(code='command.nothing_paused')
        head, *rest = [_resumed(schedule) for schedule in resumed]
        return head.model_copy(update={'lines': tuple(rest)})

    return resume
