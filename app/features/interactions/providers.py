from typing import override

from lib.container import ContainerContract, ProviderContract

from .sources.sqlalchemy import InteractionApprovalRecord, InteractionRecord

__all__ = (
    'InteractionApprovalRecord',
    'InteractionProvider',
    'InteractionRecord',
)


class InteractionProvider(ProviderContract):
    @override
    def __call__(self, container: ContainerContract) -> None:
        pass
