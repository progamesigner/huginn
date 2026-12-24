import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import override
from uuid import UUID

from app.contracts.channels import (
    ChannelNotifierContract,
    ChannelReplyContract,
    ChatExclusiveContract,
    MessageOptions,
    ReplyArtifact,
    ToolPhase,
    TurnEnding,
)
from app.contracts.runs import LocalRunsContract, RunOrigin, ScheduledTurnContract
from app.core.channels import ReplyDelivery, conversation_lock_key
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.contracts import RunGuidance, TurnServiceContract, guided
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.tools.config import TOOLS
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock

_LOCK_TTL = timedelta(seconds=30)
_LOCK_WAIT_ATTEMPTS = 60
_LOCK_WAIT_INTERVAL = 1.0


class _ScheduleReply(ReplyDelivery, ChannelReplyContract):
    def __init__(self) -> None:
        self.events = tuple[UUID, ...]()
        self.fragments = list[str]()
        self.stopped = False

    @override
    async def bind_events(self, events: tuple[UUID, ...]) -> bool:
        self.events += events
        return True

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


def _request(
    agent: str,
    channel: str,
    chat: str,
    prompt: str,
    origin: RunOrigin | None,
    exclusive: tuple[tuple[str, str], ...],
) -> TurnRequest:
    return TurnRequest(
        run_depth=origin.depth if origin is not None else 0,
        conversation_id=origin.conversation_id if origin is not None else None,
        agent_run_id=origin.run_id
        if origin is not None and origin.interaction_id is None
        else None,
        trigger_schedule_id=origin.trigger_schedule_id if origin is not None else None,
        channel=channel,
        chat=chat,
        thread_key=origin.thread_key if origin is not None else '',
        policy=RoutingPolicy(agent=agent),
        denied_tools=frozenset(origin.denied_tools if origin is not None else ()),
        participants=origin.participants if origin is not None else (),
        prompts=(
            TurnPrompt(
                source='trigger'
                if origin is None or origin.interaction_id is None
                else None,
                origin='interaction'
                if origin is not None and origin.interaction_id is not None
                else 'template'
                if origin is not None and origin.run_id is not None
                else 'user',
                interaction_id=origin.interaction_id if origin is not None else None,
                actor=origin.actor if origin is not None else 'schedule',
                text=prompt,
                account=origin.account if origin is not None else None,
                handle=origin.handle if origin is not None else None,
                display_name=origin.display_name if origin is not None else None,
                memory_scope=origin.memory_scope if origin is not None else None,
                bindings=origin.bindings if origin is not None else (),
                exclusive_bindings=exclusive,
            ),
        ),
    )


class ScheduledTurnRunner(ScheduledTurnContract):
    def __init__(
        self,
        config: Callable[[], HuginnConfig],
        turns: Callable[[], TurnServiceContract | None],
        notifier: Callable[[], ChannelNotifierContract | None],
        *,
        redis: Callable[[], RedisContract | None] = lambda: None,
        exclusive: Callable[[], ChatExclusiveContract | None] = lambda: None,
        runs: Callable[[], LocalRunsContract | None] = lambda: None,
        logger: Logger | None = None,
        identities: Callable[[], IdentityResolutionServiceContract | None] = (
            lambda: None
        ),
    ) -> None:
        self.identities = identities
        self.runs = runs
        self.exclusive = exclusive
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
        thread_key = origin.thread_key if origin is not None else ''
        exclusive = tuple[tuple[str, str], ...]()
        if origin is not None:
            origin, exclusive = await IdentityResolutionServiceContract.reload(
                self.identities(),
                origin,
            )
        request = _request(agent, channel, chat, prompt, origin, exclusive)
        ran = False

        async def work() -> None:
            nonlocal ran
            await turns.handle(request, reply)
            ran = True
            try:
                answer = ''.join(reply.fragments).strip()
                notifier = self.notifier()
                if answer and notifier is not None and not reply.stopped:
                    if reply.events:
                        for event in reply.events:
                            await notifier.notify(channel, chat, answer, event_id=event)
                    else:
                        sent = await notifier.notify(
                            channel,
                            chat,
                            answer,
                            MessageOptions(urgency='normal'),
                            thread_key=thread_key,
                        )
                        if sent is not None and sent.external_id:
                            await reply.sent(sent.external_id)
            except Exception:
                if self.logger is not None:
                    self.logger.exception(
                        'Could not deliver completed turn for %s:%s',
                        channel,
                        chat,
                    )

        try:
            exclusive = self.exclusive()
            if exclusive is not None and exclusive.accepts(channel):
                await exclusive.run(channel, chat, work, thread_key=thread_key)
            elif (redis := self.redis()) is not None and self.logger is not None:
                lock = RedisLock(
                    redis,
                    conversation_lock_key(channel, chat, thread_key),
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
                        await work()
                finally:
                    await lock.release()
            else:
                await work()

        except Exception, asyncio.CancelledError:
            if not ran:
                raise
            if self.logger is not None:
                self.logger.exception(
                    'Could not finish chat cleanup for %s:%s',
                    channel,
                    chat,
                )
        return ran

    @override
    async def answer(
        self,
        run: UUID,
        attempt: int,
        prompt: str,
        origin: RunOrigin,
    ) -> None:
        turns, runs = self.turns(), self.runs()
        if turns is None or runs is None:
            raise RuntimeError('No turn service answers scheduled turns')
        origin, exclusive = await IdentityResolutionServiceContract.reload(
            self.identities(),
            origin,
        )
        request = _request(
            origin.agent,
            origin.channel,
            origin.chat,
            prompt,
            origin,
            exclusive,
        ).model_copy(
            update={
                'agent_run_id': run,
                'agent_run_attempt': attempt,
                'background': True,
            },
        )
        # NOTE: the saved answer is what the outbox delivers, so the reply has nothing to send
        with guided(RunGuidance(runs, run)):
            await turns.handle(request, _ScheduleReply())
