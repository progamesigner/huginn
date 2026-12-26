from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import InboundMessage, MessageOptions
from app.contracts.runs import RunOrigin
from app.features.agents.entities import SelectionPolicy

from .entities import (
    ActionProposal,
    Interaction,
    InteractionSpec,
    ResponseInput,
    TaskReview,
)


class ApprovalServiceContract(ABC):
    """Single-use button approvals of one exact payload."""

    @abstractmethod
    async def claim(self, account: UUID, payload: dict[str, JsonValue]) -> bool:
        """Spend an approval of exactly this payload; True at most once for each."""

    @abstractmethod
    async def waiting(self, account: UUID, payload: dict[str, JsonValue]) -> bool:
        """Whether a card for exactly this payload still awaits its answer."""

    @abstractmethod
    async def opened(self, run: UUID) -> bool:
        """Whether a card that this run created still awaits its answer."""

    @abstractmethod
    async def discard(self, account: UUID, payload: dict[str, JsonValue]) -> None:
        """Cancel the tool-call cards of exactly this payload that still wait."""


class InteractionServiceContract(ABC):
    @property
    @abstractmethod
    def durable(self) -> bool: ...

    @abstractmethod
    async def create(
        self,
        channel: str,
        chat: str,
        spec: InteractionSpec | ActionProposal | TaskReview,
        *,
        delivery: MessageOptions | None = None,
        acceptance: Callable[[AsyncSession], Awaitable[Interaction | None]]
        | None = None,
        thread_key: str = '',
    ) -> tuple[Interaction, bool]: ...

    @abstractmethod
    async def edit_message(
        self,
        identifier: UUID,
        text: str,
        options: MessageOptions,
        closed_label: str | None = None,
        *,
        closed_label_code: str | None = None,
    ) -> None: ...

    @abstractmethod
    async def replace_message(
        self,
        channel: str,
        chat: str,
        message: str,
        previous: UUID | None,
        spec: InteractionSpec | None,
        text: str,
        options: MessageOptions,
    ) -> Interaction | None: ...

    @abstractmethod
    async def worker_input(
        self,
        session: AsyncSession,
        run: UUID,
        attempt: int,
        *,
        action: Literal['read', 'cancel', 'consume'] = 'read',
    ) -> Interaction | None: ...

    @abstractmethod
    async def get(self, identifier: UUID, wait: float = 0) -> Interaction: ...

    @abstractmethod
    async def by_anchor(self, anchor: UUID) -> Interaction: ...

    @abstractmethod
    async def pending(
        self,
        channel: str,
        chat: str,
        thread_key: str = '',
    ) -> tuple[Interaction, ...]: ...

    @abstractmethod
    async def resolve(
        self,
        identifier: UUID,
        account: UUID | None,
        answer: ResponseInput,
        *,
        channel: str,
        chat: str,
        via: str = 'api',
        inbound: tuple[InboundMessage, str] | None = None,
    ) -> Interaction: ...

    async def resolve_once(
        self,
        identifier: UUID,
        account: UUID | None,
        answer: ResponseInput,
        *,
        channel: str,
        chat: str,
        via: str = 'api',
        inbound: tuple[InboundMessage, str] | None = None,
        origin: RunOrigin | None = None,
    ) -> tuple[Interaction, bool]:
        return await self.resolve(
            identifier,
            account,
            answer,
            channel=channel,
            chat=chat,
            via=via,
            inbound=inbound,
        ), False

    @abstractmethod
    async def match(
        self,
        channel: str,
        chat: str,
        account: UUID | None,
        text: str,
        reply_to: str | None,
        selection: SelectionPolicy | None,
        thread_key: str = '',
        inbound: tuple[InboundMessage, str] | None = None,
    ) -> Interaction | None: ...

    @abstractmethod
    async def cancel_one(self, identifier: UUID) -> None: ...

    @abstractmethod
    async def cancel(self, channel: str, chat: str, thread_key: str = '') -> None: ...

    @abstractmethod
    async def retries(self, interaction: UUID) -> bool:
        """Whether the turn of an answer needs no new request, or give the answer up."""

    @abstractmethod
    async def give_up(
        self,
        interaction: UUID,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Close an approval whose turn failed, before the person is asked to try again."""

    @abstractmethod
    async def release(self, session: AsyncSession, runs: Sequence[UUID]) -> bool:
        """Close the tool cards of runs that ended badly; True if one is carried out."""

    @abstractmethod
    async def sweep(self) -> None: ...

    @abstractmethod
    async def lock(self, interaction: Interaction, label: str) -> None: ...

    @staticmethod
    def numbered(interaction: Interaction) -> str:
        return '\n'.join(
            (
                interaction.prompt,
                *(
                    f'{index + 1}. {choice.label}'
                    for index, choice in enumerate(interaction.choices)
                ),
                *(f'[{link.label}]({link.value})' for link in interaction.links),
            ),
        )
