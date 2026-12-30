from typing import Annotated, Literal

from pydantic import Field, RootModel, SecretStr

from app.core.config.exceptions import InvalidConfigError
from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.features.agents.config import AGENTS, validate_decision_model
from app.features.channels.config import CHANNELS
from lib.decision import MAX_CHOICES

type TriggerSession = Literal['shared', 'per_delivery']


class GitHubTriggerConfig(ConfigValue):
    kind: Annotated[Literal['github'], Field()]
    secret: Annotated[SecretStr, Field(min_length=1)]
    repository: Annotated[str, Field(pattern=r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')]
    events: Annotated[tuple[str, ...], Field(min_length=1)] = ('push',)
    agent: Annotated[str, Field(min_length=1)]
    channel: Annotated[str, Field(min_length=1)]
    chat: Annotated[str, Field(min_length=1)]
    as_handle: Annotated[str | None, Field(min_length=1)] = None
    rate_limit_per_min: Annotated[int, Field(ge=1, le=10000)] = 30
    # NOTE: shared runs in (channel, chat) so follow-up messages keep the trigger's context
    session: Annotated[TriggerSession, Field()] = 'shared'


class GenericTriggerConfig(ConfigValue):
    kind: Annotated[Literal['generic'], Field()]
    token: Annotated[SecretStr, Field(min_length=1)]
    agent: Annotated[str, Field(min_length=1)]
    channel: Annotated[str, Field(min_length=1)]
    chat: Annotated[str, Field(min_length=1)]
    as_handle: Annotated[str | None, Field(min_length=1)] = None
    rate_limit_per_min: Annotated[int, Field(ge=1, le=10000)] = 30
    session: Annotated[TriggerSession, Field()] = 'shared'


class DecisionTriggerConfig(ConfigValue):
    kind: Annotated[Literal['decision'], Field()]
    token: Annotated[SecretStr, Field(min_length=1)]
    model: Annotated[str, Field(min_length=1)]
    instructions: Annotated[str, Field(min_length=1)]
    choices: Annotated[dict[str, str], Field(min_length=1, max_length=MAX_CHOICES)]


type TurnTriggerConfig = GitHubTriggerConfig | GenericTriggerConfig
type TriggerConfig = Annotated[
    TurnTriggerConfig | DecisionTriggerConfig,
    Field(discriminator='kind'),
]


class TriggersConfig(RootModel[dict[str, TriggerConfig]]):
    root: dict[str, TriggerConfig] = Field(default_factory=dict)


def _validate(config: HuginnConfig) -> None:
    agents = config.section(AGENTS).root
    channels = config.section(CHANNELS).root
    for name, trigger in config.section(TRIGGERS).root.items():
        if isinstance(trigger, DecisionTriggerConfig):
            validate_decision_model(config, f'triggers.{name}.model', trigger.model)
            continue
        if trigger.agent not in agents:
            raise InvalidConfigError(
                f'triggers.{name}.agent must name a configured agent',
            )
        if trigger.channel not in channels:
            raise InvalidConfigError(
                f'triggers.{name}.channel must name a configured channel',
            )


TRIGGERS = SectionSpec('triggers', TriggersConfig, validate=_validate)
