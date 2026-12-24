from app.core.config.registry import SectionSpec
from app.core.config.schema import ConfigValue

from .entities import DigestTime


class TasksConfig(ConfigValue):
    # NOTE: for people who chose no time themselves; unset sends them no digest
    digest: DigestTime | None = None


TASKS = SectionSpec('tasks', TasksConfig)
