from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import JsonValue

from app.contracts.channels import DECISION_DONE
from app.features.conversations.delivery import DeliveryReceipt
from app.features.conversations.repositories.ownership import load_owned
from app.features.conversations.sources.sqlalchemy import EventRecord
from tests.helpers.clock import FakeClock
from tests.unit.app.features.conversations.test_delivery_worker import claim


async def test_owner_state_table_across_every_revision_source() -> None:
    root_id, original, replacement, foreign = [uuid4() for _ in range(4)]
    request = {'text': 'Original', 'actions': []}
    root = EventRecord(
        id=root_id,
        conversation_id=uuid4(),
        api_key='key',
        kind='card',
        interaction_id=original,
        occurred_at=FakeClock().now(),
        body={'request': request},
    )

    def snapshot(
        text: str,
        label: str | None,
        interaction: object,
        deleted: bool = False,
    ) -> dict[str, JsonValue]:
        return {
            'content': {'text': text, 'actions': []},
            'closed_label': label,
            'interaction_id': str(interaction) if interaction else None,
            'interaction_ids': [
                str(original),
                *([str(replacement)] if interaction == replacement else []),
            ],
            'deleted': deleted,
        }

    def display(label: str) -> dict[str, JsonValue]:
        return {
            'actions_only': True,
            'text': 'Presentation only',
            'delivery': {
                'options': {
                    'actions': [
                        {'kind': 'decision', 'value': DECISION_DONE, 'label': label},
                    ],
                },
            },
        }

    rows = [
        (
            'API edit',
            'revision',
            {'owner': snapshot('Edited', None, original)},
            ('Edited', None, original, False),
        ),
        (
            'system cancel',
            'revision',
            display('Cancelled'),
            ('Edited', None, original, False),
        ),
        (
            'API cancel',
            'revision',
            display('Merged') | {'owner': snapshot('Edited', 'Merged', original)},
            ('Edited', 'Merged', original, False),
        ),
        (
            'system expire',
            'revision',
            display('⌛ Expired'),
            ('Edited', 'Merged', original, False),
        ),
        (
            'decision mark',
            'revision',
            display('✓ Yes'),
            ('Edited', 'Merged', original, False),
        ),
        (
            'run controls',
            'revision',
            {'actions_only': True, 'delivery': {'options': {'actions': []}}},
            ('Edited', 'Merged', original, False),
        ),
        (
            'agent edit',
            'revision',
            {
                'text': 'Agent changed text',
                'delivery': {'options': {'blocks': [], 'actions': []}},
            },
            ('Edited', 'Merged', original, False),
        ),
        (
            'system controller',
            'revision',
            {'delivery': {'controller_set': True, 'interaction': str(foreign)}},
            ('Edited', 'Merged', original, False),
        ),
        (
            'system card',
            'card',
            {'text': 'Foreign card', 'choices': []},
            ('Edited', 'Merged', original, False),
        ),
        (
            'API replace',
            'revision',
            {
                'owner': snapshot('Replaced', None, replacement),
                'delivery': {'controller_set': True, 'interaction': str(replacement)},
            },
            ('Replaced', None, replacement, False),
        ),
        (
            'API cancel again',
            'revision',
            display('Done') | {'owner': snapshot('Replaced', 'Done', replacement)},
            ('Replaced', 'Done', replacement, False),
        ),
        (
            'system retraction',
            'retraction',
            {},
            ('Replaced', 'Done', replacement, False),
        ),
        (
            'API delete',
            'retraction',
            {'owner': snapshot('Replaced', 'Done', replacement, True)},
            ('Replaced', 'Done', replacement, True),
        ),
        (
            'controls after delete',
            'revision',
            display('Cancelled'),
            ('Replaced', 'Done', replacement, True),
        ),
    ]
    session = MagicMock()
    repository = MagicMock()
    repository.for_event = AsyncMock(
        return_value=(
            claim().model_copy(update={'status': 'sent', 'external_message_id': '7'}),
        ),
    )
    repository.controller = AsyncMock(
        return_value=SimpleNamespace(interaction_id=foreign),
    )
    repository.receipt_status = AsyncMock(
        return_value=DeliveryReceipt(status='pending'),
    )
    events = [root]
    with patch(
        'app.features.conversations.repositories.ownership.DeliveryRepository',
        return_value=repository,
    ):
        for name, kind, body, expected in rows:
            events.append(
                EventRecord(
                    id=uuid4(),
                    kind=kind,
                    interaction_id=foreign if kind == 'card' else None,
                    body=body,
                ),
            )
            session.get = AsyncMock(
                side_effect=[
                    SimpleNamespace(chat_id=uuid4()),
                    SimpleNamespace(channel='tg', chat_id='42'),
                ],
            )
            session.scalars = AsyncMock(return_value=tuple(events))
            owned, _ = await load_owned(session, root, MagicMock())
            assert foreign not in owned.interaction_ids
            assert isinstance(owned.content, dict)
            assert (
                owned.content,
                owned.closed_label,
                owned.interaction_id,
                owned.deleted,
            ) == ({'text': expected[0], 'actions': []}, *expected[1:]), name
        repository.receipt_status.return_value = DeliveryReceipt(status='failed')
        session.get = AsyncMock(
            side_effect=[
                SimpleNamespace(chat_id=uuid4()),
                SimpleNamespace(channel='tg', chat_id='42'),
            ],
        )
        owned, _ = await load_owned(session, root, MagicMock())
        assert not owned.deleted
    repository.controller.assert_not_awaited()


async def test_cancel_lookup_selects_only_cards_with_global_ordering() -> None:
    from app.features.conversations.repositories.ownership import (
        EventOwnershipRepository,
    )

    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    assert (
        await EventOwnershipRepository(session, MagicMock(), FakeClock().now()).find(
            'key',
            uuid4(),
            interaction=True,
        )
        is None
    )
    statement = session.scalar.call_args.args[0]
    assert 'card' in statement.compile().params.values()
    assert 'ORDER BY conversation_event.occurred_at, conversation_event.id' in str(
        statement,
    )
    assert 'ORDER BY conversation_event.seq' not in str(statement)


@pytest.mark.parametrize('kind', ['revision', 'retraction', 'reaction'])
@pytest.mark.parametrize('controller', [False, True])
async def test_system_outbox_writers_never_attach_an_api_owner_snapshot(
    kind: str,
    controller: bool,
) -> None:
    from copy import deepcopy

    from app.features.conversations.outbox import OutboxService

    root = SimpleNamespace(
        id=uuid4(),
        conversation_id=uuid4(),
        body={'owner': {'closed_label': 'Merged'}},
    )
    original = deepcopy(root.body)
    session = MagicMock()
    session.get = AsyncMock(
        return_value=SimpleNamespace(chat_id=uuid4(), id=root.conversation_id),
    )
    repository = MagicMock()
    repository.root = AsyncMock(return_value=root)
    events = MagicMock()
    events.append = AsyncMock(return_value=[SimpleNamespace(id=uuid4())])
    with (
        patch(
            'app.features.conversations.outbox.DeliveryRepository',
            return_value=repository,
        ),
        patch('app.features.conversations.outbox.EventRepository', return_value=events),
        patch('app.features.conversations.outbox.bind_conversation', new=AsyncMock()),
    ):
        await OutboxService(MagicMock(), MagicMock(), FakeClock()).revise(
            session,
            root.id,
            kind,
            controller_set=controller,
            interaction=uuid4(),
        )
    draft = events.append.call_args.args[1][0]
    assert 'owner' not in draft.body
    assert draft.author == 'system'
    assert root.body == original
