import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, cast, get_args
from uuid import UUID

from lib.command import Argument, Option, Typer, echo, resolve

from .contracts import JobServiceContract
from .entities import ADMIN, Job, JobNotify, JobSpec, JobStatus

cli = Typer(no_args_is_help=True, help='Queue work for Sleipnir runners.')

_NOTIFY = get_args(JobNotify.__value__)


def _line(job: Job) -> str:
    origin = (
        f'{job.origin_channel}:{job.origin_chat or "-"}' if job.origin_channel else '-'
    )
    return (
        f'{job.id} {job.kind} {job.status} attempt={job.attempt}/{job.max_attempts}'
        f' by={job.created_by} origin={origin} {job.error or ""}'
    ).rstrip()


@cli.command('create')
def create(
    kind: Annotated[str, Argument(help='What the job is, e.g. dream or test.')],
    executor: Annotated[
        list[str],
        Option(
            '--executor',
            '-e',
            help='An executor a runner serves; repeat in order.',
        ),
    ],
    prompt: Annotated[
        Path | None,
        Option('--prompt', help='A file whose text becomes payload.prompt.'),
    ] = None,
    payload: Annotated[
        str,
        Option('--payload', help='The payload as a JSON object.'),
    ] = '{}',
    origin: Annotated[
        str | None,
        Option('--origin', help='channel:chat the job belongs to and reports to.'),
    ] = None,
    notify: Annotated[
        str,
        Option('--notify', help=f'What the origin hears: {", ".join(_NOTIFY)}.'),
    ] = 'failure',
    timeout: Annotated[
        int,
        Option('--timeout', help='Seconds the job may run.'),
    ] = 1800,
    attempts: Annotated[int, Option('--attempts', help='Claims allowed in total.')] = 2,
    priority: Annotated[int, Option('--priority', help='Higher runs first.')] = 0,
    not_before: Annotated[
        datetime | None,
        Option('--not-before', help='Do not hand it out before this time.'),
    ] = None,
    expires: Annotated[
        int,
        Option('--expires', help='Seconds it may wait unclaimed; 0 waits forever.'),
    ] = 86400,
    key: Annotated[str | None, Option('--key', help='Idempotency key.')] = None,
) -> None:
    body = json.loads(payload)
    if not isinstance(body, dict):
        raise SystemExit('--payload must be a JSON object')
    if prompt is not None:
        body['prompt'] = prompt.read_text()
    if notify not in _NOTIFY:
        raise SystemExit(f'--notify must be one of {", ".join(_NOTIFY)}')
    where = None
    if origin is not None:
        channel, _, chat = origin.partition(':')
        if not channel or not chat:
            raise SystemExit('--origin must be channel:chat')
        where = (channel, chat)

    job, created = asyncio.run(
        resolve(JobServiceContract).create(
            ADMIN,
            JobSpec(
                kind=kind,
                executors=tuple(executor),
                payload=body,
                timeout_s=timeout,
                max_attempts=attempts,
                priority=priority,
                not_before=not_before,
                expires_after=timedelta(seconds=expires) if expires else None,
                idempotency_key=key,
                origin=where,
                notify=cast(JobNotify, notify),
            ),
        ),
    )
    echo(f'{job.id} {job.status}{"" if created else " (already queued by this key)"}')


@cli.command('list')
def list_jobs(
    status: Annotated[
        list[str] | None,
        Option('--status', '-s', help='Only these statuses; repeat for more.'),
    ] = None,
    kind: Annotated[str | None, Option('--kind', help='Only this kind.')] = None,
    limit: Annotated[int, Option('--limit', help='How many recent jobs.')] = 20,
) -> None:
    page = asyncio.run(
        resolve(JobServiceContract).list(
            ADMIN,
            statuses=cast(list[JobStatus], status or []),
            kind=kind,
            limit=limit,
        ),
    )
    for job in page.runs:
        echo(_line(job))


@cli.command('get')
def get(job: Annotated[UUID, Argument(help='The job id.')]) -> None:
    detail = asyncio.run(resolve(JobServiceContract).get(ADMIN, job))
    echo(_line(detail.run))
    for attempt in detail.attempts:
        echo(
            f'  #{attempt.number} {attempt.status} {attempt.executor}'
            f' started={attempt.started_at} {attempt.error or ""}'.rstrip(),
        )
    if detail.run.output is not None:
        echo(json.dumps(detail.run.output, ensure_ascii=False, indent=2))


@cli.command('cancel')
def cancel(job: Annotated[UUID, Argument(help='The job id.')]) -> None:
    done = asyncio.run(resolve(JobServiceContract).cancel(ADMIN, job))
    echo(f'{done.id} {done.status}')
