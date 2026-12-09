from typing import Annotated

from pydantic import Field

from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.core.config.types import DurationSeconds


class LimitsConfig(ConfigValue):
    max_run_depth: Annotated[int, Field(ge=0, le=10)] = 5
    schedule_min_interval: Annotated[DurationSeconds, Field(ge=60)] = 60.0
    schedule_max_per_conversation: Annotated[int, Field(ge=1, le=100)] = 10
    callback_max_ttl: Annotated[DurationSeconds, Field(ge=60, le=2592000)] = 604800.0
    default_trigger_rate_per_min: Annotated[int, Field(ge=1, le=10000)] = 30


def _describe_limits(config: HuginnConfig) -> list[str]:
    limits = config.section(LIMITS)
    return [
        (
            f'limits: max_run_depth={limits.max_run_depth} '
            f'schedule_min_interval={int(limits.schedule_min_interval)}s '
            f'schedule_max={limits.schedule_max_per_conversation} '
            f'trigger_rate={limits.default_trigger_rate_per_min}/min'
        ),
    ]


LIMITS = SectionSpec('limits', LimitsConfig, describe=_describe_limits)
