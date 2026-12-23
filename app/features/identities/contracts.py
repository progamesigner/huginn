from abc import ABC, abstractmethod
from uuid import UUID

from app.contracts.runs import RunOrigin
from lib.result import Result

from .entities import (
    ExternalIdentity,
    IssuedIdentityLinkInvite,
    LinkedPrincipal,
    Principal,
    User,
)
from .exceptions import IdentityUnavailableError, InvalidIdentityLinkError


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

    @staticmethod
    async def current_user(
        identities: IdentityResolutionServiceContract | None,
        account: str,
    ) -> User:
        """The account as it is now; fails instead of leaving a caller old facts."""
        user = None
        if identities is not None:
            user = await identities.find_by_id(UUID(account))
        if user is None:
            raise IdentityUnavailableError(f'account {account} cannot be read')
        return user

    @staticmethod
    async def reload(
        identities: IdentityResolutionServiceContract | None,
        origin: RunOrigin,
    ) -> tuple[RunOrigin, tuple[tuple[str, str], ...]]:
        """A stored origin with today's library facts, and which bindings are exclusive."""
        if origin.account is None:
            return origin, ()
        user = await IdentityResolutionServiceContract.current_user(
            identities,
            origin.account,
        )
        current = origin.model_copy(
            update={
                'handle': user.handle,
                'memory_scope': user.memory_scope,
                'bindings': user.bindings,
            },
        )
        return current, user.exclusive_bindings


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
