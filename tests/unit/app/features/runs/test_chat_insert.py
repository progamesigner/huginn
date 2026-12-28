from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.runs.repositories.repository import upsert_conversation
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock


@pytest.mark.parametrize('conflict', [False, True])
async def test_only_a_chat_conflict_needs_a_second_statement(conflict: bool) -> None:
    session = AsyncMock(spec=AsyncSession)
    chat = uuid4()
    session.scalar.side_effect = [None, chat] if conflict else [chat]
    assert (
        await upsert_conversation(
            session,
            GUIDManager(),
            'fixture',
            '1',
            FakeClock().now(),
        )
        == chat
    )
    session.execute.assert_not_awaited()
    statements = [
        str(call.args[0].compile(dialect=dialect()))
        for call in session.scalar.await_args_list
    ]
    assert 'DO NOTHING RETURNING' in statements[0]
    if conflict:
        assert len(statements) == 2
        assert statements[1].startswith('SELECT')
    else:
        assert len(statements) == 1
