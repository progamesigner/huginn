from collections.abc import Callable
from typing import override
from uuid import UUID

from app.contracts.channels import (
    ChannelReplyContract,
    ReplyArtifact,
    ToolPhase,
    TurnEnding,
)
from app.contracts.runs import (
    LocalRunsContract,
    RunClaim,
    RunOrigin,
    ScheduledTurnContract,
)
from app.core.channels import ReplyDelivery
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.contracts import RunGuidance, TurnServiceContract, guided
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.tools.config import TOOLS


class _ScheduleReply(ReplyDelivery, ChannelReplyContract):
    @override
    async def bind_events(self, events: tuple[UUID, ...]) -> bool:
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
        pass

    @override
    async def on_tool(self, name: str, phase: ToolPhase) -> None:
        pass

    @override
    async def unfinished(self, ending: TurnEnding) -> None:
        pass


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
        *,
        runs: Callable[[], LocalRunsContract | None] = lambda: None,
        identities: Callable[[], IdentityResolutionServiceContract | None] = (
            lambda: None
        ),
    ) -> None:
        self.identities = identities
        self.runs = runs
        self.config = config
        self.turns = turns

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
    async def answer(
        self,
        claim: RunClaim,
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
                'claim': claim,
                'background': origin.interaction_id is None and origin.run_id is None,
            },
        )
        # NOTE: the saved answer is what the outbox delivers, so the reply has nothing to send
        with guided(RunGuidance(runs, claim)):
            await turns.handle(request, _ScheduleReply())
