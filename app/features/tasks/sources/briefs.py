from collections.abc import Callable
from typing import override

from app.contracts.tasks import TaskLifecycleContract
from app.features.agents.config import AgentConfig
from app.features.agents.contracts import ToolHarvest, ToolSource
from app.features.agents.entities import TurnScope


class TaskBriefSource(ToolSource):
    """Tells a native turn about its task; a runner's run gets the same at its claim."""

    def __init__(self, tasks: Callable[[], TaskLifecycleContract]) -> None:
        self.tasks = tasks

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        brief = None if scope.run_id is None else await self.tasks().brief(scope.run_id)
        return ToolHarvest(context=() if brief is None else (brief,))
