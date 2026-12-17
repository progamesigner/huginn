import json
from typing import override
from uuid import UUID

from pydantic import JsonValue

from app.contracts.channels import (
    ChannelReplyContract,
    ReplyArtifact,
    ToolPhase,
    TurnEnding,
)
from app.contracts.notices import Notice
from app.contracts.runs import RunFrame, RunStreamContract
from app.core.channels import ReplyDelivery
from app.features.blobs.contracts import BlobServiceContract
from lib.observability import create_logger

from .runs import CAPACITY

logger = create_logger(__name__)
_MAX_BYTES = 1024 * 1024


class RunStreamReply(ReplyDelivery, ChannelReplyContract):
    def __init__(
        self,
        stream: RunStreamContract,
        run: UUID,
        owner: str,
        *,
        blobs: BlobServiceContract | None = None,
        grant_owner: str | None = None,
    ) -> None:
        self.stream, self.run, self.owner = stream, run, owner
        self.blobs, self.grant_owner = blobs, grant_owner
        self.ending = None
        self.finished = False
        self.child = None
        self.size = 0

    async def emit(
        self,
        event: str,
        data: dict[str, JsonValue],
        ending: str | None = None,
    ) -> None:
        from typing import cast

        from app.contracts.runs import RunEnding

        self.size += (
            len(event.encode())
            + len(json.dumps(data, ensure_ascii=False).encode())
            + 64
        )
        if ending is None and self.size > _MAX_BYTES:
            raise RuntimeError('Run progress limit exceeded')
        try:
            await self.stream.append(
                str(self.run),
                self.owner,
                [RunFrame(event=event, data=data)],
                cast(RunEnding | None, ending),
            )
        except Exception:
            logger.exception('Could not publish run progress')

    @override
    async def start(self) -> None:
        pass

    @override
    async def on_routed(self, agent: str) -> None:
        await self.emit('routed', {'agent': agent})

    @override
    async def on_run(self, run: UUID) -> None:
        if run != self.run:
            self.child = run
            await self.emit('run', {'id': str(run), 'url': f'/v1/runs/{run}/events'})

    @override
    async def on_text(self, fragment: str) -> None:
        if self.child is not None:
            child, self.child = self.child, None
            try:
                frames = await self.stream.recent(str(self.run), self.owner, CAPACITY)
                streamed = ''.join(
                    str(frame.data['text'])
                    for frame in frames
                    if frame.event == 'delta'
                    and frame.data.get('child_run') == str(child)
                    and isinstance(frame.data.get('text'), str)
                )
                if streamed and fragment.startswith(streamed):
                    fragment = fragment[len(streamed) :]
            except Exception:
                logger.exception('Could not read forwarded child text')
        if fragment:
            await self.emit('delta', {'text': fragment})

    @override
    async def on_tool(self, name: str, phase: ToolPhase) -> None:
        await self.emit('tool', {'name': name, 'phase': phase})

    @override
    async def on_notice(self, notice: Notice) -> None:
        if notice.code == 'runner_handover':
            self.child = None
        from app.features.notices.providers import public_notice_body

        await self.emit('notice', public_notice_body(notice.model_dump(mode='json')))

    @override
    async def on_artifact(self, artifact: ReplyArtifact) -> None:
        if self.blobs is not None and self.grant_owner is not None:
            try:
                await self.blobs.grant(
                    UUID(artifact.blob),
                    self.grant_owner,
                    filename=artifact.name,
                )
            except Exception:
                logger.exception('Could not grant artifact access')
                await self.on_notice(Notice(code='attachment_unavailable'))
                return
        await self.emit(
            'attachment',
            {
                'blob': artifact.blob,
                'kind': artifact.kind,
                'mime': artifact.mime,
                'name': artifact.name,
                'size': artifact.size,
                'url': f'/v1/blobs/{artifact.blob}',
            },
        )

    @override
    async def unfinished(self, ending: TurnEnding) -> None:
        self.ending = 'cancelled' if ending == 'cancelled' else 'error'

    @override
    async def finish(self) -> None:
        if not self.finished:
            self.finished = True
            ending = self.ending or 'done'
            await self.emit(ending, {}, ending)

    async def fail(self) -> None:
        self.ending = 'error'
        await self.finish()

    @override
    async def abandon(self) -> None:
        await self.fail()

    @override
    async def close(self) -> None:
        pass
