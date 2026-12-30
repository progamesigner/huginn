import re
from typing import Annotated

from pydantic import BaseModel, Field, RootModel, SecretStr

from app.contracts.runs import EXECUTOR_PATTERN
from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue
from app.features.agents.config import AGENTS

from .exceptions import InvalidRunnerConfigError

EXECUTOR = re.compile(EXECUTOR_PATTERN)


class RunnerConfig(ConfigValue):
    token: Annotated[SecretStr, Field()]


class RunnerConfigList(RootModel[dict[str, RunnerConfig]]):
    pass


def _describe_runners(config: HuginnConfig) -> list[str]:
    runners = config.section(RUNNERS).root
    if not runners:
        return []
    entries = ', '.join(sorted(runners))
    return [f'runners: {entries}']


def _validate_runners(config: HuginnConfig) -> None:
    for agent in (
        config.section(AGENTS).root.values() if AGENTS.key in config.sections else ()
    ):
        runner = agent.group.runner
        if (
            runner
            and runner.executor.partition('/')[0] not in config.section(RUNNERS).root
        ):
            raise InvalidRunnerConfigError('group.runner requires a configured runner')
    owners = dict[str, str]()
    for name, runner in config.section(RUNNERS).root.items():
        base = f'runners.{name}'
        token = runner.token.get_secret_value()
        if not token:
            raise InvalidRunnerConfigError(f'{base}.token: must not be empty')
        if owners.setdefault(token, name) != name:
            raise InvalidRunnerConfigError(
                f'{base}.token: duplicates runners.{owners[token]}',
            )


def build_sections() -> list[SectionSpec[BaseModel]]:
    return [RUNNERS]


RUNNERS = SectionSpec(
    'runners',
    RunnerConfigList,
    describe=_describe_runners,
    validate=_validate_runners,
)
