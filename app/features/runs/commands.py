import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, cast, get_args
from uuid import UUID

from lib.command import Argument, Option, Typer, echo, resolve

from .contracts import RunServiceContract
from .entities import ADMIN, Run, RunNotify, RunSpec, RunStatus

cli = Typer(no_args_is_help=True, help='Queue work for Sleipnir runners.')

_NOTIFY = get_args(RunNotify.__value__)


def _line(run: Run) -> str:
    origin = (
        f'{run.origin_channel}:{run.origin_chat or "-"}' if run.origin_channel else '-'
    )
    return (
        f'{run.id} {run.kind} {run.status} attempt={run.attempt}/{run.max_attempts}'
        f' by={run.created_by} origin={origin} {run.error or ""}'
    ).rstrip()


@cli.command('create')
def create(
    kind: Annotated[str, Argument(help='What the run is, e.g. dream or test.')],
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
        Option('--origin', help='channel:chat the run belongs to and reports to.'),
    ] = None,
    notify: Annotated[
        str,
        Option('--notify', help=f'What the origin hears: {", ".join(_NOTIFY)}.'),
    ] = 'failure',
    timeout: Annotated[
        int,
        Option('--timeout', help='Seconds the run may run.'),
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

    run, created = asyncio.run(
        resolve(RunServiceContract).create(
            ADMIN,
            RunSpec(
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
                notify=cast(RunNotify, notify),
            ),
        ),
    )
    echo(f'{run.id} {run.status}{"" if created else " (already queued by this key)"}')


@cli.command('list')
def list_runs(
    status: Annotated[
        list[str] | None,
        Option('--status', '-s', help='Only these statuses; repeat for more.'),
    ] = None,
    kind: Annotated[str | None, Option('--kind', help='Only this kind.')] = None,
    limit: Annotated[int, Option('--limit', help='How many recent runs.')] = 20,
) -> None:
    page = asyncio.run(
        resolve(RunServiceContract).list(
            ADMIN,
            statuses=cast(list[RunStatus], status or []),
            kind=kind,
            limit=limit,
        ),
    )
    for run in page.runs:
        echo(_line(run))


@cli.command('get')
def get(run: Annotated[UUID, Argument(help='The run id.')]) -> None:
    detail = asyncio.run(resolve(RunServiceContract).get(ADMIN, run))
    echo(_line(detail.run))
    for attempt in detail.attempts:
        echo(
            f'  #{attempt.number} {attempt.status} {attempt.executor}'
            f' started={attempt.started_at} {attempt.error or ""}'.rstrip(),
        )
    if detail.run.output is not None:
        echo(json.dumps(detail.run.output, ensure_ascii=False, indent=2))


@cli.command('cancel')
def cancel(run: Annotated[UUID, Argument(help='The run id.')]) -> None:
    done = asyncio.run(resolve(RunServiceContract).cancel(ADMIN, run))
    echo(f'{done.id} {done.status}')
