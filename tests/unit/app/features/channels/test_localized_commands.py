from typing import Literal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts.notices import Notice
from app.features.identities.contracts import IdentityManagementServiceContract
from app.features.identities.entities import LinkedPrincipal
from tests.unit.app.features.channels.test_command_handlers import (
    FakeIdentities,
    command,
    inbound,
    make_handlers,
)


@pytest.mark.parametrize(
    ('name', 'key', 'value'),
    [('language', 'locale', 'ja'), ('timezone', 'time_zone', 'Asia/Taipei')],
)
async def test_locale_commands_use_shared_settings_and_structured_confirmation(
    name: str,
    key: str,
    value: str,
) -> None:
    handlers, _ = make_handlers(identities=FakeIdentities(linked=frozenset({'77'})))
    management = AsyncMock(spec=IdentityManagementServiceContract)
    management.update_settings.return_value = LinkedPrincipal(
        user_id=uuid4(),
        external_identity_id=uuid4(),
        handle='person',
        locale='ja',
        time_zone='Asia/Taipei',
    )
    handlers.management = lambda: management
    result = await getattr(handlers, name)(command(name, value), inbound())
    assert isinstance(result, Notice)
    assert result.code == f'command.{name}_updated'
    management.update_settings.assert_awaited_once_with(
        'telegram',
        'support_bot',
        '77',
        **{key: value},
    )


@pytest.mark.parametrize('name', ['language', 'timezone'])
async def test_anonymous_query_and_private_write_guard(name: str) -> None:
    handlers, _ = make_handlers()
    result = await getattr(handlers, name)(command(name), inbound())
    assert isinstance(result, Notice)
    assert result.code == f'command.{name}_status'
    refused = await getattr(handlers, name)(
        command(name, 'ja'),
        inbound().model_copy(update={'private': False}),
    )
    assert refused == Notice(code='command.private_identity')


async def test_all_builtin_handlers_have_catalog_descriptions_and_new_commands() -> (
    None
):
    _handlers, registry = make_handlers()
    assert {'language', 'timezone'} <= set(registry.names())
    assert all(
        item.description_code == 'menu.' + item.name for item in registry.listing()
    )
    assert await registry.dispatch(command('missing'), inbound()) == Notice(
        code='command.unknown_with_choices',
        params={
            'name': 'missing',
            'choices': ', '.join('/' + name for name in registry.names()),
        },
    )


@pytest.mark.parametrize(
    ('name', 'value'),
    [('language', 'fr'), ('timezone', '+08:00'), ('timezone', 'Missing/Zone')],
)
async def test_invalid_settings_are_translated_and_do_not_write(
    name: str,
    value: str,
) -> None:
    handlers, _ = make_handlers(identities=FakeIdentities(linked=frozenset({'77'})))
    management = AsyncMock(spec=IdentityManagementServiceContract)
    handlers.management = lambda: management
    notice = await getattr(handlers, name)(command(name, value), inbound())
    assert notice.code == f'command.{name}_invalid'
    management.update_settings.assert_not_awaited()


@pytest.mark.parametrize('name', ['language', 'timezone'])
async def test_unlinked_settings_write_is_refused(name: str) -> None:
    handlers, _ = make_handlers()
    notice = await getattr(handlers, name)(command(name, 'ja'), inbound())
    assert notice == Notice(code='command.anonymous')


@pytest.mark.parametrize(('name', 'value'), [('language', 'ja'), ('timezone', 'UTC')])
@pytest.mark.parametrize('reason', ['unlinked', 'invalid_settings'])
async def test_settings_errors_distinguish_an_unlink_race_from_invalid_values(
    name: str,
    value: str,
    reason: Literal['unlinked', 'invalid_settings'],
) -> None:
    from app.features.identities.exceptions import IdentitySettingsError

    handlers, _ = make_handlers(identities=FakeIdentities(linked=frozenset({'77'})))
    management = AsyncMock(spec=IdentityManagementServiceContract)
    management.update_settings.side_effect = IdentitySettingsError(reason)
    handlers.management = lambda: management
    notice = await getattr(handlers, name)(command(name, value), inbound())
    assert notice == Notice(
        code='command.anonymous' if reason == 'unlinked' else f'command.{name}_invalid',
    )
    management.update_settings.assert_awaited_once()
