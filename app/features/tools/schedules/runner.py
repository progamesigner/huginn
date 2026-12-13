import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import override
from uuid import UUID

from app.contracts.channels import (
    ChannelNotifierContract,
    ChannelReplyContract,
    ReplyArtifact,
    ToolPhase,
    TurnEnding,
)
from app.contracts.runs import RunOrigin, ScheduledTurnContract
from app.core.channels import conversation_lock_key
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.tools.config import TOOLS
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock

_LOCK_TTL = timedelta(seconds=30)
_LOCK_WAIT_ATTEMPTS = 60
_LOCK_WAIT_INTERVAL = 1.0


class _ScheduleReply(ChannelReplyContract):
    def __init__(self) -> None:
        self.fragments = list[str]()
        self.stopped = False

    @override
    async def start(self) -> None:
        pass

    @override
    async def abandon(self) -> None:
        pass

    @override
    async def finish(self) -> None:
        pass

    @override
    async def on_artifact(self, artifact: ReplyArtifact) -> None:
        pass

    @override
    async def on_routed(self, agent: str) -> None:
        pass

    @override
    async def on_run(self, run: UUID) -> None:
        pass

    @override
    async def on_text(self, fragment: str) -> None:
        self.fragments.append(fragment)

    @override
    async def on_tool(self, name: str, phase: ToolPhase) -> None:
        pass

    @override
    async def unfinished(self, ending: TurnEnding) -> None:
        # NOTE: a turn the chat stopped posts nothing, as a stopped chat turn shows no more
        self.stopped = self.stopped or ending == 'cancelled'


class ScheduledTurnRunner(ScheduledTurnContract):
    def __init__(
        self,
        config: Callable[[], HuginnConfig],
        turns: Callable[[], TurnServiceContract | None],
        notifier: Callable[[], ChannelNotifierContract | None],
        *,
        redis: Callable[[], RedisContract | None] = lambda: None,
        logger: Logger | None = None,
    ) -> None:
        self.config = config
        self.turns = turns
        self.notifier = notifier
        self.redis = redis
        self.logger = logger

    @override
    def enabled(self) -> bool:
        tools = self.config().section(TOOLS).root
        return any(
            getattr(tool, 'kind', None) == 'schedules' for tool in tools.values()
        )

    @override
    def accepts(self, agent: str) -> bool:
        return agent in self.config().section(AGENTS).root

    @override
    async def run(
        self,
        agent: str,
        channel: str,
        chat: str,
        prompt: str,
        origin: RunOrigin | None,
    ) -> bool:
        turns = self.turns()
        if turns is None:
            return False
        reply = _ScheduleReply()
        request = TurnRequest(
            run_depth=origin.depth if origin is not None else 0,
            channel=channel,
            chat=chat,
            policy=RoutingPolicy(agent=agent),
            prompts=(
                TurnPrompt(
                    actor=origin.actor if origin is not None else 'schedule',
                    text=prompt,
                    account=origin.account if origin is not None else None,
                    handle=origin.handle if origin is not None else None,
                    display_name=origin.display_name if origin is not None else None,
                    memory_scope=origin.memory_scope if origin is not None else None,
                    bindings=origin.bindings if origin is not None else (),
                ),
            ),
        )
        redis = self.redis()
        if redis is not None and self.logger is not None:
            lock = RedisLock(
                redis,
                conversation_lock_key(channel, chat),
                ttl=_LOCK_TTL,
                logger=self.logger,
            )
            acquired = False
            for _ in range(_LOCK_WAIT_ATTEMPTS):
                if await lock.acquire():
                    acquired = True
                    break
                await asyncio.sleep(_LOCK_WAIT_INTERVAL)
            if not acquired:
                self.logger.warning(
                    'Scheduled turn skipped; conversation %s:%s stayed busy',
                    channel,
                    chat,
                )
                return False
            try:
                async with lock.renew():
                    await turns.handle(request, reply)
            finally:
                await lock.release()
        else:
            await turns.handle(request, reply)

        answer = ''.join(reply.fragments).strip()
        notifier = self.notifier()
        if answer and notifier is not None and not reply.stopped:
            await notifier.notify(channel, chat, answer)
        return True
