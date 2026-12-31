import json

import pytest

from app.exts.telegram.endpoints import _inbound
from tests.helpers.logging import make_logger


def body(**message: object) -> bytes:
    return json.dumps(
        {
            'update_id': 42,
            'message': {
                'message_id': 7,
                'date': 1_721_600_000,
                'chat': {'id': 123, 'type': 'private'},
                'from': {'id': 456, 'is_bot': False, 'first_name': 'Han'},
                **message,
            },
        },
    ).encode()


def photo(width: int, height: int, file_size: int) -> dict[str, object]:
    return {
        'file_id': f'photo-{width}x{height}',
        'file_unique_id': f'unique-{width}x{height}',
        'width': width,
        'height': height,
        'file_size': file_size,
    }


def test_inbound_carries_no_attachment_for_a_text_message() -> None:
    message = _inbound('support', body(text='hello'), logger=make_logger())

    assert message is not None
    assert message.text == 'hello'
    assert message.attachments == ()


def test_inbound_carries_the_photo_size_that_fits() -> None:
    message = _inbound(
        'support',
        body(
            caption='what is this',
            photo=[photo(90, 60, 900), photo(1280, 960, 400_000)],
        ),
        logger=make_logger(),
    )

    assert message is not None
    assert message.text == 'what is this'
    assert len(message.attachments) == 1
    attachment = message.attachments[0]
    assert attachment.kind == 'image'
    assert attachment.mime == 'image/jpeg'
    assert attachment.reference == 'photo-1280x960'
    assert attachment.unique == 'unique-1280x960'
    assert (attachment.width, attachment.height) == (1280, 960)
    assert attachment.size == 400_000


def test_inbound_carries_a_photo_without_a_caption() -> None:
    message = _inbound(
        'support',
        body(photo=[photo(1280, 960, 400_000)]),
        logger=make_logger(),
    )

    assert message is not None
    assert message.text == ''
    assert len(message.attachments) == 1


def test_inbound_drops_a_photo_no_size_of_which_fits() -> None:
    message = _inbound(
        'support',
        body(photo=[photo(6000, 4000, 9_000_000)]),
        logger=make_logger(),
    )

    assert message is not None
    assert message.attachments == ()


def test_inbound_carries_a_voice_note() -> None:
    message = _inbound(
        'support',
        body(
            voice={
                'file_id': 'voice-file',
                'file_unique_id': 'voice-unique',
                'duration': 12,
                'mime_type': 'audio/ogg',
                'file_size': 8_000,
            },
        ),
        logger=make_logger(),
    )

    assert message is not None
    assert len(message.attachments) == 1
    attachment = message.attachments[0]
    assert attachment.kind == 'audio'
    assert attachment.mime == 'audio/ogg'
    assert attachment.reference == 'voice-file'
    assert attachment.unique == 'voice-unique'
    assert attachment.duration == 12
    assert attachment.size == 8_000


def test_inbound_falls_back_to_the_vendor_voice_mime() -> None:
    message = _inbound(
        'support',
        body(
            voice={
                'file_id': 'voice-file',
                'file_unique_id': 'voice-unique',
                'duration': 12,
            },
        ),
        logger=make_logger(),
    )

    assert message is not None
    assert message.attachments[0].mime == 'audio/ogg'


def test_inbound_carries_an_audio_file() -> None:
    message = _inbound(
        'support',
        body(
            audio={
                'file_id': 'audio-file',
                'file_unique_id': 'audio-unique',
                'duration': 154,
                'mime_type': 'audio/mpeg',
                'file_size': 2_000_000,
            },
        ),
        logger=make_logger(),
    )

    assert message is not None
    assert len(message.attachments) == 1
    attachment = message.attachments[0]
    assert attachment.kind == 'audio'
    assert attachment.mime == 'audio/mpeg'
    assert attachment.reference == 'audio-file'


def test_inbound_carries_a_document_with_its_filename() -> None:
    message = _inbound(
        'support',
        body(
            document={
                'file_id': 'document-file',
                'file_unique_id': 'document-unique',
                'file_name': 'report.xlsx',
                'mime_type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                'file_size': 12_000,
            },
        ),
        logger=make_logger(),
    )

    assert message is not None
    assert len(message.attachments) == 1
    attachment = message.attachments[0]
    assert attachment.kind == 'document'
    assert attachment.name == 'report.xlsx'
    assert attachment.size == 12_000


def test_inbound_carries_both_a_photo_and_a_voice_note() -> None:
    message = _inbound(
        'support',
        body(
            photo=[photo(1280, 960, 400_000)],
            voice={
                'file_id': 'voice-file',
                'file_unique_id': 'voice-unique',
                'duration': 3,
            },
        ),
        logger=make_logger(),
    )

    assert message is not None
    assert [attachment.kind for attachment in message.attachments] == ['image', 'audio']


def test_inbound_discards_an_update_without_a_message() -> None:
    assert (
        _inbound(
            'support',
            json.dumps({'update_id': 42}).encode(),
            logger=make_logger(),
        )
        is None
    )


def test_inbound_discards_an_unparseable_update() -> None:
    assert _inbound('support', b'not json', logger=make_logger()) is None


def test_inbound_lands_the_body_of_an_unparseable_update(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # NOTE: "land the raw payload first" is the point of the webhook rule, and a reader
    # that cannot parse an update is the only moment anybody needs the bytes back
    unparseable = b'{"update_id": 42, "message": "a sentence, not an object"}'

    with caplog.at_level('ERROR'):
        assert _inbound('support', unparseable, logger=make_logger()) is None

    assert 'a sentence, not an object' in caplog.text


def entity(offset: int, length: int, type_: str = 'bot_command') -> dict[str, object]:
    return {'type': type_, 'offset': offset, 'length': length}


def test_inbound_reads_a_command_off_the_vendor_entities() -> None:
    message = _inbound(
        'support',
        body(text='/new', entities=[entity(0, 4)]),
        logger=make_logger(),
    )

    assert message is not None
    assert message.command is not None
    assert message.command.name == 'new'
    assert message.command.args == ''


def test_inbound_keeps_what_follows_a_command_as_its_arguments() -> None:
    message = _inbound(
        'support',
        body(text='/register  ABC123 ', entities=[entity(0, 9)]),
        logger=make_logger(),
    )

    assert message is not None
    assert message.command is not None
    assert message.command.name == 'register'
    assert message.command.args == 'ABC123'


def test_inbound_drops_the_bot_mention_from_a_group_command() -> None:
    # NOTE: telegram writes /cmd@botname in groups, and the mention is addressing, not
    # part of the command the app registered
    message = _inbound(
        'support',
        body(text='/help@huginn_bot please', entities=[entity(0, 16)]),
        logger=make_logger(),
    )

    assert message is not None
    assert message.command is not None
    assert message.command.name == 'help'
    assert message.command.args == 'please'


def test_inbound_ignores_a_command_that_does_not_open_the_message() -> None:
    # NOTE: only the first token invokes; a slash mid-sentence is the user talking
    message = _inbound(
        'support',
        body(text='ask it with /help next time', entities=[entity(12, 5)]),
        logger=make_logger(),
    )

    assert message is not None
    assert message.command is None
    assert message.text == 'ask it with /help next time'


def test_inbound_ignores_an_entity_that_is_not_a_command() -> None:
    message = _inbound(
        'support',
        body(text='@someone hello', entities=[entity(0, 8, 'mention')]),
        logger=make_logger(),
    )

    assert message is not None
    assert message.command is None


def test_inbound_lowercases_the_command_name() -> None:
    message = _inbound(
        'support',
        body(text='/NEW', entities=[entity(0, 4)]),
        logger=make_logger(),
    )

    assert message is not None
    assert message.command is not None
    assert message.command.name == 'new'


def test_inbound_carries_no_command_for_ordinary_text() -> None:
    message = _inbound('support', body(text='hello'), logger=make_logger())

    assert message is not None
    assert message.command is None


def test_inbound_names_the_vendor_that_delivered_it() -> None:
    # NOTE: identity is keyed by provider and realm, so a command handler that never
    # sees the channel config still has to learn which vendor this came from
    message = _inbound('support', body(text='hello'), logger=make_logger())

    assert message is not None
    assert message.kind == 'telegram'
    assert message.channel == 'support'


def press(data: str, *, message: bool = True) -> bytes:
    query = dict[str, object](
        id='q1',
        data=data,
        **{'from': {'id': 456, 'is_bot': False, 'first_name': 'Han'}},
    )
    if message:
        query['message'] = {
            'message_id': 70,
            'date': 1_721_600_000,
            'chat': {'id': 123, 'type': 'group'},
            'text': 'Working on it.',
            'from': {'id': 999, 'is_bot': True, 'first_name': 'Bot'},
        }
    return json.dumps({'update_id': 43, 'callback_query': query}).encode()


def test_a_cancel_button_press_arrives_as_the_command_it_spells() -> None:
    run = '00000000-0000-7000-8000-0000000000aa'
    message = _inbound('support', press(f'/cancel {run}'), logger=make_logger())

    assert message is not None
    assert (message.chat, message.id, message.user, message.event) == (
        '123',
        '70',
        '456',
        '43',
    )
    assert message.command is not None
    assert (message.command.name, message.command.args) == ('cancel', run)
    assert not message.private
    assert message.callback_query_id == 'q1'


@pytest.mark.parametrize('data', ['approve', '/reset', '/new', '/cancelled', 'cancel'])
def test_decision_presses_arrive_as_plain_text_replies(data: str) -> None:
    message = _inbound('support', press(data), logger=make_logger())

    assert message is not None
    assert (message.chat, message.user, message.event) == ('123', '456', '43')
    assert message.text == data
    assert message.command is None
    assert (message.reply_to, message.reply_text) == ('70', 'Working on it.')
    assert message.callback_query_id == 'q1'
    assert not message.private


def test_a_press_without_a_message_is_discarded() -> None:
    assert (
        _inbound('support', press('/cancel', message=False), logger=make_logger())
        is None
    )


def test_decision_press_replies_to_a_caption_in_a_private_chat() -> None:
    update = json.loads(press('approve'))
    source = update['callback_query']['message']
    source['chat']['type'] = 'private'
    source['caption'] = source.pop('text')
    message = _inbound('support', json.dumps(update).encode(), logger=make_logger())

    assert message is not None
    assert message.private
    assert message.user == '456'
    assert message.reply_to == '70'
    assert message.reply_text == 'Working on it.'
    assert message.command is None


def test_decision_press_keeps_the_pressed_label() -> None:
    update = json.loads(press('approve'))
    update['callback_query']['message']['reply_markup'] = {
        'inline_keyboard': [
            [
                {'text': 'Reject', 'callback_data': 'reject'},
                {'text': 'Approve', 'callback_data': 'approve'},
            ],
        ],
    }
    message = _inbound('support', json.dumps(update).encode(), logger=make_logger())

    assert message is not None
    assert message.decision_label == 'Approve'


def test_selected_decision_button_starts_no_turn() -> None:
    assert _inbound('support', press('huginn:chosen'), logger=make_logger()) is None


def test_interaction_press_is_parsed_without_treating_it_as_legacy_text() -> None:
    from uuid import UUID

    identifier = UUID('00000000-0000-7000-8000-0000000000aa')
    message = _inbound('support', press(f'i:{identifier.hex}:2'), logger=make_logger())
    assert message is not None
    assert message.interaction_id == identifier
    assert message.interaction_choice_index == 2
    assert message.command is None


_PRIVATE = {'id': 123, 'type': 'private'}
_FORUM = {'id': -100123, 'type': 'supergroup', 'is_forum': True}


@pytest.mark.parametrize(
    ('place', 'thread_key'),
    [
        ({}, ''),
        ({'message_thread_id': 9, 'is_topic_message': True}, '9'),
        ({'chat': _FORUM, 'message_thread_id': 9, 'is_topic_message': True}, '9'),
        # NOTE: Telegram also numbers a chain of replies, and refuses sends to it
        ({'message_thread_id': 9}, ''),
        ({'chat': _FORUM, 'message_thread_id': 9}, ''),
        ({'message_thread_id': 0, 'is_topic_message': True}, ''),
    ],
)
def test_a_message_carries_the_topic_it_was_written_in(
    place: dict[str, object],
    thread_key: str,
) -> None:
    message = _inbound('support', body(text='hi', **place), logger=make_logger())

    assert message is not None
    assert message.thread_key == thread_key
    assert ('thread_key' in message.model_dump()) is bool(thread_key)


def test_a_press_carries_the_topic_of_its_card() -> None:
    update = json.loads(press('approve'))
    update['callback_query']['message'] |= {
        'chat': _PRIVATE,
        'message_thread_id': 9,
        'is_topic_message': True,
    }
    message = _inbound('support', json.dumps(update).encode(), logger=make_logger())

    assert message is not None
    assert message.thread_key == '9'


@pytest.mark.parametrize(
    'event',
    [
        {'forum_topic_created': {'name': 'Trips', 'icon_color': 7322096}},
        {'forum_topic_edited': {'name': 'Travel'}},
        {'forum_topic_closed': {}},
        {'forum_topic_reopened': {}},
        {'general_forum_topic_hidden': {}},
        {'general_forum_topic_unhidden': {}},
    ],
)
def test_managing_a_topic_starts_no_turn(event: dict[str, object]) -> None:
    update = body(message_thread_id=9, is_topic_message=True, **event)

    assert _inbound('support', update, logger=make_logger()) is None


@pytest.mark.parametrize(
    'event',
    [
        {'new_chat_members': [{'id': 5, 'is_bot': False, 'first_name': 'Ann'}]},
        {'left_chat_member': {'id': 5, 'is_bot': False, 'first_name': 'Ann'}},
        {'new_chat_title': 'Trips'},
        {'new_chat_photo': []},
        {'delete_chat_photo': True},
        {'group_chat_created': True},
        {'supergroup_chat_created': True},
        {'message_auto_delete_timer_changed': {'message_auto_delete_time': 60}},
        {'migrate_to_chat_id': -100},
        {'migrate_from_chat_id': -5},
        {'pinned_message': {'message_id': 3, 'date': 0, 'chat': _PRIVATE}},
        {'video_chat_scheduled': {'start_date': 1}},
        {'video_chat_started': {}},
        {'video_chat_ended': {'duration': 1}},
        {'video_chat_participants_invited': {'users': []}},
        {'boost_added': {'boost_count': 1}},
    ],
)
def test_a_service_message_starts_no_turn(event: dict[str, object]) -> None:
    assert _inbound('support', body(**event), logger=make_logger()) is None


def test_discard_bot_echo() -> None:
    sender = {'id': 41, 'is_bot': True, 'first_name': 'Bot'}
    assert (
        _inbound('support', body(**{'from': sender}, text='echo'), logger=make_logger())
        is None
    )


def test_external_bot_is_never_a_sender_but_can_be_a_reply_target() -> None:
    source = body(
        **{
            'from': {
                'id': 5,
                'is_bot': True,
                'first_name': 'Test',
                'username': 'ExternalBot',
            },
        },
    )
    assert _inbound('support', source, logger=make_logger()) is None
    reply = body(text='continue', reply_to_message=json.loads(source)['message'])
    message = _inbound('support', reply, logger=make_logger())
    assert message is not None
    assert message.reply_bot == 'ExternalBot'


def test_anonymous_admin_can_speak_without_asserting_a_member_identity() -> None:
    chat = {'id': -123, 'type': 'supergroup'}
    sender = {'id': 41, 'is_bot': True, 'first_name': 'Anonymous'}
    update = body(chat=chat, sender_chat=chat, text='question', **{'from': sender})
    message = _inbound('support', update, logger=make_logger())
    assert message is not None
    assert message.user is None
