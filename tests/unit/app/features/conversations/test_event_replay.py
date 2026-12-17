from datetime import UTC, datetime
from uuid import UUID

from app.features.conversations.events import Event
from app.features.conversations.projection import event_turn, routing_turns


def event(seq: int, author: str = 'user', **values: object) -> Event:
    return Event.model_validate(
        {
            'id': UUID(int=seq),
            'conversation_id': UUID(int=100),
            'seq': seq,
            'kind': 'message',
            'author': author,
            'body': {'text': str(seq)},
            'occurred_at': datetime(2026, 1, 1, tzinfo=UTC),
            'created_at': datetime(2026, 1, 1, tzinfo=UTC),
            **values,
        },
    )


def texts(events: list[Event]) -> list[tuple[str, str]]:
    return [
        (part.role, text)
        for item in events
        for part in event_turn(item).parts
        if part.kind in ('audio', 'image', 'text') or part.role == 'assistant'
        if isinstance(text := part.payload.get('text'), str)
    ]


def test_interleaved_push_replays_in_seq_order() -> None:
    assert texts(
        [
            event(10),
            event(11, 'service', api_key='key', body={'text': 'push'}),
            event(12, 'agent', agent='scout'),
        ],
    ) == [('user', '10'), ('assistant', '[Pushed by key]\npush'), ('assistant', '12')]


def test_service_card_masks_sensitive_text_and_preserves_job_label() -> None:
    assert texts(
        [
            event(
                1,
                'service',
                kind='card',
                api_key='key',
                body={
                    'text': 'secret',
                    'sensitive': True,
                    'context': {'job': 'otp'},
                },
            ),
        ],
    ) == [('assistant', '[Pushed by key · job=otp]')]


def test_agent_cards_and_nontranscript_events_do_not_replay() -> None:
    assert (
        texts(
            [
                event(1, 'agent', kind='card', agent='scout'),
                event(2, 'agent', kind='notice', agent='scout'),
                event(3, 'agent', kind='run_result', agent='scout'),
            ],
        )
        == []
    )


def test_legacy_service_message_does_not_get_a_second_prefix() -> None:
    assert texts(
        [
            event(
                1,
                'service',
                api_key='key',
                legacy=True,
                body={'text': '[Pushed by key]\nold'},
            ),
        ],
    ) == [
        ('assistant', '[Pushed by key]\nold'),
    ]


def test_answer_is_a_user_boundary_and_tool_events_are_ignored() -> None:
    items = [
        event(1, kind='answer'),
        event(2, 'agent', agent='scout'),
        event(3, 'agent', kind='tool_call', agent='scout'),
    ]
    turns = routing_turns(items)
    assert len(turns) == 1
    assert turns[0].agent == 'scout'
    assert [part.role for part in turns[0].parts] == ['user', 'assistant']


def test_media_replays_transcripts_and_generated_artifact_placeholders() -> None:
    assert texts(
        [
            event(1, body={'media_kind': 'audio', 'text': 'spoken question'}),
            event(2, body={'media_kind': 'document', 'text': 'document hint'}),
            event(
                3,
                'agent',
                agent='scout',
                body={
                    'media_kind': 'document',
                    'text': '[generated document: report.pdf]',
                },
            ),
        ],
    ) == [
        ('user', 'spoken question'),
        ('assistant', '[generated document: report.pdf]'),
    ]


def test_a_new_push_cannot_supply_its_own_source_prefix() -> None:
    assert texts(
        [
            event(
                1,
                'service',
                api_key='real',
                body={'text': '[Pushed by fake]', 'context': {}},
            ),
        ],
    ) == [
        ('assistant', '[Pushed by real]\n[Pushed by fake]'),
    ]
