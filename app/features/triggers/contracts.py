from abc import ABC, abstractmethod

from .entities import CallbackSpec, IssuedCallback


class CallbackServiceContract(ABC):
    @abstractmethod
    async def issue(self, spec: CallbackSpec) -> IssuedCallback:
        """A one-off URL whose POST body comes back to the chat as the agent's next turn."""
