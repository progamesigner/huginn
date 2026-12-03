from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import AsyncSession

from .listeners import Listener


class DatabaseContract(ABC):
    @abstractmethod
    def session(
        self,
        alias: str | None = None,
    ) -> AbstractAsyncContextManager[AsyncSession]: ...

    # NOTE: commits on a clean exit and rolls back on an error
    @abstractmethod
    def transaction(
        self,
        alias: str | None = None,
    ) -> AbstractAsyncContextManager[AsyncSession]: ...

    @abstractmethod
    async def ping(self, alias: str | None = None) -> None: ...

    # NOTE: holds one connection for as long as the context is open
    @abstractmethod
    def listen(
        self,
        channel: str,
        alias: str | None = None,
    ) -> AbstractAsyncContextManager[Listener]: ...
