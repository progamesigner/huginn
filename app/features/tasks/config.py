from typing import Annotated

from pydantic import Field

from app.core.config.registry import SectionSpec
from app.core.config.schema import ConfigValue


class TasksConfig(ConfigValue):
    # NOTE: HH:MM in the time zone of the chat's person; unset sends no digest
    digest: Annotated[str | None, Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')] = None


TASKS = SectionSpec('tasks', TasksConfig)
