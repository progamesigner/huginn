from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from app.contracts.jobs import RunnerUnavailableError


def test_runner_unavailable_passes_through_a_context_manager() -> None:
    @contextmanager
    def guarded():
        yield

    back = datetime(2026, 12, 10, tzinfo=UTC)
    with pytest.raises(RunnerUnavailableError) as raised, guarded():
        raise RunnerUnavailableError('every executor is rate limited', back)
    assert (raised.value.reason, raised.value.retry_at) == (
        'every executor is rate limited',
        back,
    )
