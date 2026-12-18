import random
from datetime import timedelta

import pytest
from telegramify_markdown import utf16_len

from app.exts.telegram.delivery import split_text
from app.exts.telegram.types import MessageEntity
from app.features.conversations.delivery import DeliveryPlan, retry_delay


def test_split_preserves_paragraphs_sentences_entities_and_whitespace() -> None:
    text = 'First paragraph.\n\nSecond sentence. Third sentence. 😀😀中文'
    parts = split_text(text, (), 24)
    assert ''.join(part.text for part in parts) == text
    assert parts[0].text == 'First paragraph.\n\n'
    assert all(utf16_len(part.text) <= 24 for part in parts)
    assert all(part.text.strip() for part in parts if part.send)


def test_expandable_quote_and_entity_offsets_survive_splitting() -> None:
    text = 'Hello.\n\n' + 'quote here' + '\n\nGoodbye.'
    entity = MessageEntity(type='expandable_blockquote', offset=8, length=10)
    parts = split_text(text, (entity,), 18)
    assert ''.join(part.text for part in parts) == text
    assert any(part.text.startswith('quote here') for part in parts)
    quotes = [e for part in parts for e in part.entities]
    assert len(quotes) == 1
    assert quotes[0].length == 10
    assert quotes[0].offset == 0


@pytest.mark.parametrize('seed', range(30))
def test_split_properties_for_unicode_and_long_whitespace(seed: int) -> None:
    rng = random.Random(seed)
    text = ''.join(
        rng.choices(['中', '😀', 'a', '。', '. ', '\n\n', ' ' * 80], k=80 + seed),
    )
    entities = (MessageEntity(type='bold', offset=0, length=utf16_len(text)),)
    parts = split_text(text, entities, 64)
    assert ''.join(part.text for part in parts) == text
    assert parts == split_text(text, entities, 64)
    assert all(0 < utf16_len(part.text) <= 64 for part in parts)
    assert all(part.text.strip() for part in parts if part.send)
    for part in parts:
        for entity in part.entities:
            assert (
                0
                <= entity.offset
                < entity.offset + entity.length
                <= utf16_len(part.text)
            )


@pytest.mark.parametrize('text', ['', ' ', '\n' * 9000])
def test_empty_display_has_no_transport_parts(text: str) -> None:
    parts = split_text(text, (), 4096)
    assert ''.join(part.text for part in parts) == text
    assert not any(part.send for part in parts)


def test_timeout_scales_with_upload_size_and_lease_exceeds_timeout() -> None:
    text = DeliveryPlan(operation='message', payload={'text': 'hello'})
    upload = DeliveryPlan(operation='artifact', payload={'size': 50 * 1024 * 1024})
    edit = DeliveryPlan(operation='edit', payload={'text': 'hello'})
    assert text.timeout_s == 90
    assert edit.timeout_s == 30
    assert upload.timeout_s > 400
    assert upload.lease == timedelta(seconds=upload.timeout_s + 30)


def test_retry_respects_rate_limit_and_bounded_backoff() -> None:
    assert retry_delay(1, jitter=0) == timedelta(seconds=1)
    assert retry_delay(8, jitter=0) == timedelta(seconds=128)
    assert retry_delay(100, jitter=0) == timedelta(seconds=300)
    assert retry_delay(1, jitter=0.5, retry_after=500) >= timedelta(seconds=500)


@pytest.mark.parametrize('ending', ['.', '!', '。', '\uff01'])
def test_paragraph_boundary_has_priority_over_later_sentences(ending: str) -> None:
    paragraph = f'First paragraph ends here{ending}\n\n'
    parts = split_text(paragraph + 'Second para sentence. ' * 20, (), 100)
    assert parts[0].text == paragraph


def test_paragraph_separator_split_by_window_moves_to_next_part() -> None:
    parts = split_text('a' * 49 + '\n\n' + 'b' * 10, (), 50)
    assert [part.text for part in parts] == ['a' * 49, '\n\n' + 'b' * 10]
