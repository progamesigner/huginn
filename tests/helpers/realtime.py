import asyncio
import json
from base64 import b64encode
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http import HTTPStatus

from websockets.asyncio.server import Request, Response, ServerConnection, serve

from lib.observability import create_muted_logger

type Answer = Callable[[ServerConnection], Awaitable[None]]

PCM = b'\1\0' * 2400


@dataclass
class FakeRealtime:
    """Speaks the server side of the Realtime API on a real local socket."""

    answers: list[Answer]
    refusal: tuple[HTTPStatus, str] | None = None
    port: int = 0
    requests: list[Request] = field(default_factory=list)
    events: list[dict[str, object]] = field(default_factory=list)
    opened: int = 0
    closed: int = 0
    received: asyncio.Event = field(default_factory=asyncio.Event)
    idle: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.port}'

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[FakeRealtime]:
        async with serve(
            self._handle,
            '127.0.0.1',
            0,
            # NOTE: tests check that no log holds the text, which the server's own frames do
            logger=create_muted_logger('tests.realtime.server'),
            process_request=self._admit,
        ) as server:
            self.port = next(iter(server.sockets)).getsockname()[1]
            yield self

    async def settled(self) -> None:
        async with asyncio.timeout(5):
            await self.idle.wait()

    def _admit(self, connection: ServerConnection, request: Request) -> Response | None:
        self.requests.append(request)
        if self.refusal is None:
            return None
        return connection.respond(*self.refusal)

    async def _handle(self, socket: ServerConnection) -> None:
        answer = self.answers[self.opened]
        self.opened += 1
        self.idle.clear()
        try:
            await send(socket, {'type': 'session.created', 'session': {'id': 's'}})
            self.events.append(json.loads(await socket.recv()))
            self.received.set()
            await answer(socket)
            await socket.wait_closed()
        finally:
            self.closed += 1
            self.idle.set()


async def send(socket: ServerConnection, *events: dict[str, object]) -> None:
    for event in events:
        await socket.send(json.dumps(event))


def delta(pcm: bytes, item: str = 'item_1') -> dict[str, object]:
    return {
        'type': 'response.output_audio.delta',
        'item_id': item,
        'delta': b64encode(pcm).decode(),
    }


def message(
    transcript: str,
    item: str = 'item_1',
    phase: str | None = None,
) -> dict[str, object]:
    return {
        'id': item,
        'type': 'message',
        'role': 'assistant',
        'content': [{'type': 'output_audio', 'transcript': transcript}],
        **({'phase': phase} if phase else {}),
    }


def done(
    *output: dict[str, object],
    status: str = 'completed',
    details: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        'type': 'response.done',
        'response': {
            'status': status,
            'status_details': details,
            'output': list(output),
        },
    }


def replying(*events: dict[str, object]) -> Answer:
    async def answer(socket: ServerConnection) -> None:
        await send(socket, *events)

    return answer


# NOTE: the event order the Realtime conversations guide lists for spoken output
def reading(transcript: str, pcm: bytes = PCM) -> Answer:
    middle = len(pcm) // 4 * 2
    return replying(
        {'type': 'response.created', 'response': {'status': 'in_progress'}},
        {'type': 'response.output_item.added', 'item': {'id': 'item_1'}},
        {
            'type': 'response.output_audio_transcript.delta',
            'item_id': 'item_1',
            'delta': transcript,
        },
        delta(pcm[:middle]),
        delta(pcm[middle:]),
        {'type': 'response.output_audio.done', 'item_id': 'item_1'},
        done(message(transcript)),
    )
