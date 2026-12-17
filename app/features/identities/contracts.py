from abc import ABC, abstractmethod
from uuid import UUID

from lib.result import Result

from .entities import (
    ExternalIdentity,
    IssuedIdentityLinkInvite,
    LinkedPrincipal,
    Principal,
    User,
)
from .exceptions import InvalidIdentityLinkError


class IdentityLinkingServiceContract(ABC):
    @abstractmethod
    async def link(
        self,
        credential: str,
        provider: str,
        realm: str,
        external_user_id: str,
    ) -> Result[LinkedPrincipal, InvalidIdentityLinkError]: ...


class IdentityResolutionServiceContract(ABC):
    @abstractmethod
    async def resolve(
        self,
        provider: str,
        realm: str,
        external_user_id: str,
    ) -> Principal: ...

    async def observe_language(
        self,
        provider: str,
        realm: str,
        external: str,
        language_code: str,
    ) -> None:
        return None

    async def list_external(self, account: UUID) -> tuple[ExternalIdentity, ...]:
        return ()

    async def find_by_handle(self, handle: str) -> User | None:
        return None

    async def find_by_id(self, id: UUID) -> User | None:
        return None


class IdentityTargetServiceContract(ABC):
    @abstractmethod
    def resolve(self, target: str) -> tuple[str, str]: ...


class IdentityManagementServiceContract(ABC):
    @abstractmethod
    async def register(
        self,
        credential: str,
        provider: str,
        realm: str,
        external: str,
    ) -> Result[LinkedPrincipal | None, InvalidIdentityLinkError]: ...

    @abstractmethod
    async def claim(
        self,
        provider: str,
        realm: str,
        external: str,
        handle: str,
        *,
        credential: str | None = None,
        display_name: str | None = None,
    ) -> Result[LinkedPrincipal, InvalidIdentityLinkError]: ...

    @abstractmethod
    async def invite(
        self,
        provider: str,
        realm: str,
        external: str,
        target: str,
    ) -> IssuedIdentityLinkInvite: ...

    @abstractmethod
    async def update_settings(
        self,
        provider: str,
        realm: str,
        external: str,
        **settings: str | None,
    ) -> LinkedPrincipal: ...

    @abstractmethod
    async def display_name(
        self,
        provider: str,
        realm: str,
        external: str,
        name: str,
    ) -> None: ...


class IdentityMenuRefreshServiceContract(ABC):
    @abstractmethod
    async def refresh_account(self, account: UUID) -> None: ...
