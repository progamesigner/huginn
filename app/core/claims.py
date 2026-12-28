from typing import Protocol
from uuid import UUID

from app.contracts.runs import QueuedTurn, RunClaim


class Acting(Protocol):
    @property
    def run_id(self) -> UUID | None: ...

    @property
    def run_claim(self) -> RunClaim | None: ...


def acting_claim(work: Acting) -> RunClaim | None:
    """What a write names: work that comes from a run needs its claim, not just its id."""
    claim = work.run_claim
    if work.run_id is not None and (claim is None or claim.run != work.run_id):
        raise ValueError('A write for a run has to name its claim')
    return claim


def unscripted(turn: QueuedTurn) -> bool:
    """Whether no command template or workflow has to be fetched before the turn starts."""
    return not turn.prompt.startswith('/')
