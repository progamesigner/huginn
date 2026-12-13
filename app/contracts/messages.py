from abc import ABC, abstractmethod


class PushRetentionContract(ABC):
    @abstractmethod
    async def sweep(self) -> None: ...
