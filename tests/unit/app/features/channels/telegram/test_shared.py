from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr, ValidationError

from app.contracts.channels import InboundMessage
from app.core.config.exceptions import InvalidConfigError
from app.features.agents.config import DiscussionLimits
from app.features.channels.telegram.config import TelegramChannelConfig
from app.features.channels.telegram.service import route_group
from app.features.channels.telegram.turns import TelegramTurnProcessor
from app.features.identities.entities import AnonymousPrincipal


def bot(name: str) -> TelegramChannelConfig:
    return TelegramChannelConfig(
        kind='telegram',
        token=SecretStr(name),
        secret_token=SecretStr(name),
        agent=name,
        bot_username=name,
        shared_groups=(-44,),
    )


@pytest.mark.parametrize(
    ('body', 'target'),
    [
        ('hi', 'a'),
        ('  @ALL @b_bot', 'a'),
        ('@allies @b_bot', 'b'),
        ('hello @all @b_bot', 'b'),
        ('hello @b_bot!', 'b'),
        ('請@b_bot幫忙', 'b'),
        ('/new@B_BOT', 'b'),
        ('/help@outside', None),
        ('user@b_bot.com', 'a'),
        ('@a_bot and @b_bot', 'a'),
    ],
)
def test_only_target_accepts(body: str, target: str | None) -> None:
    channels = {'a': bot('a_bot'), 'b': bot('b_bot')}
    for name in channels:
        message = InboundMessage(
            channel=name,
            kind='telegram',
            chat='-44',
            event='1',
            id='2',
            text=body,
        )
        routed = route_group(channels, message)
        if name == target:
            assert routed is not None
            assert routed.channel == 'a'
            assert routed.bot_channel == target
        else:
            assert routed is None
        for other in (
            message.model_copy(update={'private': True}),
            message.model_copy(update={'chat': '-45'}),
        ):
            assert route_group(channels, other) == other


async def test_shared_actor_has_no_personal_bindings() -> None:
    identities = MagicMock()
    processor = TelegramTurnProcessor(
        MagicMock(),
        identities,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        logger=MagicMock(),
    )
    message = InboundMessage(
        channel='a',
        bot_channel='b',
        kind='telegram',
        chat='-44',
        event='1',
        id='2',
        text='hello',
        user='37',
    )
    principal = await processor._actor(bot('b_bot'), message)
    assert isinstance(principal, AnonymousPrincipal)
    identities.resolve.assert_not_called()


@pytest.mark.parametrize('field', ['token', 'agent', 'bot_username'])
def test_shared_bots_are_distinct(field: str) -> None:
    first = bot('a_bot')
    duplicate = bot('b_bot').model_copy(update={field: getattr(first, field)})
    with pytest.raises(InvalidConfigError, match='distinct'):
        first.validate_peers({'a': first, 'b': duplicate}, DiscussionLimits())


def test_unilateral_opt_in_is_invalid() -> None:
    first = bot('a_bot')
    with pytest.raises(InvalidConfigError, match='2 to 8'):
        first.validate_peers({'a': first}, DiscussionLimits())


def test_only_primary_bot_can_enable_discussion() -> None:
    first = bot('a_bot').model_copy(update={'discussion_groups': (-44,)})
    second = bot('b_bot')
    first.validate_peers({'a': first, 'b': second}, DiscussionLimits())
    with pytest.raises(InvalidConfigError, match='discussion_groups'):
        first.validate_peers({'b': second, 'a': first}, DiscussionLimits())


@pytest.mark.parametrize('count', [2, 3, 8, 9])
def test_shared_group_size(count: int) -> None:
    channels = {str(i): bot(f'bot_{i}') for i in range(count)}
    first = channels['0']
    if count == 9:
        with pytest.raises(InvalidConfigError, match='2 to 8'):
            first.validate_peers(channels, DiscussionLimits())
        return
    channels['0'] = first.model_copy(update={'discussion_groups': (-44,)})
    for channel in channels.values():
        channel.validate_peers(channels, DiscussionLimits())


@pytest.mark.parametrize('rounds', [0, True, '2', 1.5])
def test_invalid_discussion_rounds(rounds: object) -> None:
    with pytest.raises(ValidationError, match='discussion_rounds'):
        TelegramChannelConfig.model_validate(
            {**bot('a_bot').model_dump(), 'discussion_rounds': rounds},
        )


def test_discussion_rounds() -> None:
    first = bot('a_bot')
    assert first.discussion_rounds is None
    assert (
        TelegramChannelConfig.model_validate(
            {**first.model_dump(), 'discussion_rounds': 4},
        ).discussion_rounds
        == 4
    )


def test_configured_telegram_group_limits() -> None:
    from app.features.agents.config import DefaultsConfig

    limits = DefaultsConfig.model_validate(
        {
            'discussion': {
                'min_agents': 3,
                'max_agents': 9,
                'min_rounds': 2,
                'max_rounds': 5,
            },
        },
    ).discussion
    channels = {str(i): bot(f'bot_{i}') for i in range(9)}
    first = channels['0'].model_copy(
        update={'discussion_groups': (-44,), 'discussion_rounds': 5},
    )
    channels['0'] = first
    first.validate_peers(channels, limits)
    with pytest.raises(InvalidConfigError, match='shared_groups'):
        first.validate_peers({'0': first, '1': channels['1']}, limits)
    for rounds in (1, 6):
        channels['0'] = first.model_copy(update={'discussion_rounds': rounds})
        with pytest.raises(InvalidConfigError, match='discussion_rounds'):
            channels['0'].validate_peers(channels, limits)
