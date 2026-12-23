from abc import ABC, abstractmethod


class HookDisclosureServiceContract(ABC):
    @abstractmethod
    def receives(self) -> str:
        """What a hook that a document defines is given, for the approval card."""
