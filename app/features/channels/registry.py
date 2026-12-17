from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import override

from pydantic import BaseModel, JsonValue

from app.contracts.channels import (
    CommandPrivacyContract,
    InboundCommand,
    InboundMessage,
)
from app.contracts.notices import Notice
from app.features.notices.providers import render_text

from .exceptions import (
    DuplicateChannelKindError,
    DuplicateCommandError,
    UnknownChannelKindError,
)


@dataclass(frozen=True)
class CommandHelp:
    builtins: tuple[str, ...]
    scoped: tuple[tuple[str, str], ...] = ()
    hint: bool = False

    def metadata(self) -> dict[str, JsonValue]:
        return {
            'builtins': list(self.builtins),
            'scoped': [list(item) for item in self.scoped],
            'hint': self.hint,
        }


type CommandReply = Notice | CommandHelp | str
type CommandHandler = Callable[
    [InboundCommand, InboundMessage],
    Awaitable[CommandReply],
]


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    handler: CommandHandler
    description_code: str | None = None
    sensitive: bool = False

    def describe(self, locale: str) -> str:
        return (
            render_text(self.description_code, {}, locale)
            if self.description_code
            else self.description
        )


def _unknown(name: str, known: tuple[str, ...]) -> Notice:
    if not known:
        return Notice(code='command.unknown', params={'name': name})
    return Notice(
        code='command.unknown_with_choices',
        params={'name': name, 'choices': ', '.join('/' + item for item in known)},
    )


class CommandRegistry(CommandPrivacyContract):
    commands: dict[str, Command]

    def __init__(self, commands: Iterable[Command] = ()) -> None:
        self.commands = {}
        for command in commands:
            if command.name in self.commands:
                raise DuplicateCommandError(
                    f'command {command.name!r} is already registered',
                )

            self.commands[command.name] = command

    @override
    def sensitive_input(self, text: str) -> bool:
        head = text.lstrip().split(maxsplit=1)
        if not head or not head[0].startswith('/'):
            return False
        name = head[0][1:].partition('@')[0].lower()
        command = self.commands.get(name)
        return command is not None and command.sensitive

    async def dispatch(
        self,
        command: InboundCommand,
        message: InboundMessage,
    ) -> CommandReply:
        registered = self.commands.get(command.name)
        if registered is None:
            return _unknown(command.name, self.names())

        return await registered.handler(command, message)

    def listing(self) -> tuple[Command, ...]:
        return tuple(self.commands[name] for name in self.names())

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.commands))


@dataclass(frozen=True)
class ChannelKind:
    kind: str
    config: type[BaseModel]


class ChannelRegistry:
    config_models: dict[str, type[BaseModel]]

    def __init__(self, kinds: Iterable[ChannelKind] = ()) -> None:
        self.config_models = {}
        for kind in kinds:
            if kind.kind in self.config_models:
                raise DuplicateChannelKindError(
                    f'channel kind {kind.kind!r} is already registered',
                )

            self.config_models[kind.kind] = kind.config

    def get(self, kind: str) -> type[BaseModel]:
        if kind not in self.config_models:
            available = ', '.join(sorted(self.config_models)) or 'none'
            raise UnknownChannelKindError(
                f'unknown channel kind {kind!r}; available: {available}',
            )

        return self.config_models[kind]
