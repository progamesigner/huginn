import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Annotated
from uuid import UUID

from lib.command import Argument, Option, Typer, echo, resolve

from .config import EXECUTOR
from .contracts import JobServiceContract

cli = Typer(no_args_is_help=True, help='Queue work for Sleipnir runners.')


@cli.command('create')
def create(
    kind: Annotated[str, Argument(help='What the job is, e.g. dream or test.')],
    executor: Annotated[
        list[str],
        Option('--executor', '-e', help='machine/harness/account; repeat in order.'),
    ],
    prompt: Annotated[
        Path | None,
        Option('--prompt', help='A file whose text becomes payload.prompt.'),
    ] = None,
    payload: Annotated[
        str,
        Option('--payload', help='The payload as a JSON object.'),
    ] = '{}',
    notify: Annotated[
        str | None,
        Option('--notify', help='channel:chat that notify_user writes to.'),
    ] = None,
    timeout: Annotated[
        int,
        Option('--timeout', help='Seconds the job may run.'),
    ] = 1800,
    attempts: Annotated[int, Option('--attempts', help='Claims allowed in total.')] = 2,
    expires: Annotated[
        int,
        Option('--expires', help='Seconds it may wait unclaimed; 0 waits forever.'),
    ] = 86400,
    key: Annotated[str | None, Option('--key', help='Idempotency key.')] = None,
) -> None:
    for name in executor:
        if EXECUTOR.fullmatch(name) is None:
            raise SystemExit(f'{name!r} is not machine/harness/account')
    body = json.loads(payload)
    if not isinstance(body, dict):
        raise SystemExit('--payload must be a JSON object')
    if prompt is not None:
        body['prompt'] = prompt.read_text()
    origin = None
    if notify is not None:
        channel, _, chat = notify.partition(':')
        if not channel or not chat:
            raise SystemExit('--notify must be channel:chat')
        origin = (channel, chat)

    job = asyncio.run(
        resolve(JobServiceContract).create(
            kind,
            executor,
            body,
            timeout_s=timeout,
            max_attempts=attempts,
            expires_after=timedelta(seconds=expires) if expires else None,
            idempotency_key=key,
            origin=origin,
        ),
    )
    echo(f'{job.id} {job.status}')


@cli.command('list')
def list_jobs(
    limit: Annotated[int, Option('--limit', help='How many recent jobs.')] = 20,
) -> None:
    for job in asyncio.run(resolve(JobServiceContract).recent(limit)):
        echo(
            f'{job.id} {job.kind} {job.status} attempt={job.attempt}/{job.max_attempts}'
            f' {job.error or ""}'.rstrip(),
        )


@cli.command('cancel')
def cancel(job: Annotated[UUID, Argument(help='The job id.')]) -> None:
    done = asyncio.run(resolve(JobServiceContract).cancel(job))
    echo(f'{done.id} {done.status}')
