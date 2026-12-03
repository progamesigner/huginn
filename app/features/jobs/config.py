import re
from typing import Annotated

from pydantic import BaseModel, Field, RootModel, SecretStr

from app.core.config.registry import HuginnConfig, SectionSpec
from app.core.config.schema import ConfigValue

from .exceptions import InvalidRunnerConfigError

# NOTE: <machine>/<harness>/<account>; the machine is the runner that may claim it
EXECUTOR = re.compile(r'^([a-z0-9-]+)/[a-z0-9-]+/[a-z0-9._-]+$')


class RunnerConfig(ConfigValue):
    token: Annotated[SecretStr, Field()]
    executors: Annotated[tuple[str, ...], Field()] = ()


class RunnerConfigList(RootModel[dict[str, RunnerConfig]]):
    pass


def _describe_runners(config: HuginnConfig) -> list[str]:
    runners = config.section(RUNNERS).root
    if not runners:
        return []
    entries = ', '.join(
        f'{name} ({", ".join(runner.executors)})'
        for name, runner in sorted(runners.items())
    )
    return [f'runners: {entries}']


def _validate_runners(config: HuginnConfig) -> None:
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
        if not runner.executors:
            raise InvalidRunnerConfigError(
                f'{base}.executors: at least one is required',
            )
        for index, executor in enumerate(runner.executors):
            match = EXECUTOR.fullmatch(executor)
            if match is None:
                raise InvalidRunnerConfigError(
                    f'{base}.executors[{index}]: {executor!r} is not machine/harness/account',
                )
            if match.group(1) != name:
                raise InvalidRunnerConfigError(
                    f'{base}.executors[{index}]: {executor!r} belongs to another machine',
                )


def build_sections() -> list[SectionSpec[BaseModel]]:
    return [RUNNERS]


RUNNERS = SectionSpec(
    'runners',
    RunnerConfigList,
    describe=_describe_runners,
    validate=_validate_runners,
)
