import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.identities.entities import IdentitySettingsPatch, LinkedPrincipal
from app.features.identities.repositories import IdentityRepository
from lib.guid import GUIDManager
from lib.temporal import ClockManager

pytestmark = pytest.mark.integration


def repository(session: AsyncSession) -> IdentityRepository:
    return IdentityRepository(session, GUIDManager(), ClockManager())


async def test_user_handle_is_normalized_and_globally_unique(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    user = await identities.create_user(' Alice ', 'Alice Example')

    assert user.handle == 'alice'
    assert await identities.find_user('ALICE') == user

    with pytest.raises(ValueError, match='already owned'):
        await identities.create_user('alice', 'Someone else')


async def test_external_identity_is_unique_within_provider_and_realm(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    first = await identities.create_user('first', 'First')
    second = await identities.create_user('second', 'Second')
    linked = await identities.link(
        first.id,
        'telegram',
        'primary',
        '42',
        {'username': 'alice'},
    )

    assert await identities.find_external('telegram', 'primary', '42') == linked
    assert await identities.find_external('telegram', 'secondary', '42') is None
    assert dict(linked.profile) == {'username': 'alice'}

    with pytest.raises(IntegrityError):
        await identities.link(second.id, 'telegram', 'primary', '42')


async def test_user_can_link_multiple_external_identities(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    user = await identities.create_user('alice', 'Alice')

    telegram = await identities.link(user.id, 'telegram', 'primary', '42')
    slack = await identities.link(user.id, 'slack', 'swag', 'U42')

    assert await identities.list_external(user.id) == (slack, telegram)


async def test_unlink_removes_mapping_without_losing_audit_reference(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    user = await identities.create_user('alice', 'Alice')
    linked = await identities.link(user.id, 'telegram', 'primary', '42')
    event = await identities.record_audit(
        'link_succeeded',
        'telegram',
        'primary',
        user_id=user.id,
        external_identity_id=linked.id,
        metadata={'source': 'test'},
    )

    assert await identities.unlink(linked.id)
    assert await identities.find_external('telegram', 'primary', '42') is None
    assert event.external_identity_id == linked.id
    assert event.occurred_at is not None
    assert dict(event.metadata) == {'source': 'test'}


async def test_find_linked_reads_the_principal_with_its_handle(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    user = await identities.create_user('Carol', 'Carol')
    linked = await identities.link(user.id, 'telegram', 'primary', '77')

    assert await identities.find_linked('telegram', 'primary', '77') == (
        LinkedPrincipal(
            user_id=user.id,
            external_identity_id=linked.id,
            handle='carol',
            memory_scope='carol',
            bindings=(('muninn', 'user', 'carol'),),
            exclusive_bindings=(('muninn', 'user'),),
            display_name='Carol',
        )
    )
    assert await identities.find_linked('telegram', 'primary', '78') is None


async def test_settings_are_shared_across_links_and_partial_updates_preserve_bindings(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    user = await identities.create_user('settings-user', 'Original')
    await identities.link(user.id, 'telegram', 'primary', '101')
    await identities.link(user.id, 'http', 'web', 'same-person')
    bindings = await identities.list_bindings(user.id)
    updated = await identities.update_settings(
        'telegram',
        'primary',
        '101',
        IdentitySettingsPatch.model_validate(
            {
                'display_name': 'Updated',
                'locale': 'zh-tw',
                'time_zone': 'Asia/Taipei',
            },
        ),
    )
    assert (updated.display_name, updated.locale, updated.time_zone) == (
        'Updated',
        'zh-TW',
        'Asia/Taipei',
    )
    other = await identities.find_linked('http', 'web', 'same-person')
    assert other is not None
    assert (other.locale, other.time_zone) == ('zh-TW', 'Asia/Taipei')
    cleared = await identities.update_settings(
        'http',
        'web',
        'same-person',
        IdentitySettingsPatch(locale=None),
    )
    assert cleared.locale is None
    assert cleared.time_zone == 'Asia/Taipei'
    assert cleared.display_name == 'Updated'
    assert cleared.bindings == bindings
    reread = await identities.find_user_by_id(user.id)
    assert reread is not None
    assert reread.locale is None
    assert reread.time_zone == 'Asia/Taipei'
    with pytest.raises(ValueError, match='link your account'):
        await identities.update_settings(
            'telegram',
            'primary',
            'unknown',
            IdentitySettingsPatch(locale='ko'),
        )


async def test_observed_language_merges_profile_and_skips_unchanged_or_empty_values(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    user = await identities.create_user('language-user', 'Language User')
    await identities.link(
        user.id,
        'telegram',
        'primary',
        '105',
        {
            'username': 'original',
            'language_code': 'en',
        },
    )
    statements = list[str]()
    connection = (await session.connection()).sync_connection

    def record_statement(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _many: bool,
    ) -> None:
        statements.append(statement)

    event.listen(connection, 'before_cursor_execute', record_statement)
    try:
        await identities.observe_language('telegram', 'primary', '105', 'en')
        await identities.observe_language('telegram', 'primary', '105', '')
        assert not any(
            statement.lstrip().upper().startswith('UPDATE') for statement in statements
        )
        await identities.observe_language('telegram', 'primary', '105', 'ja')
    finally:
        event.remove(connection, 'before_cursor_execute', record_statement)
    session.expire_all()
    linked = await identities.find_external('telegram', 'primary', '105')
    assert linked is not None
    assert dict(linked.profile) == {'username': 'original', 'language_code': 'ja'}
    principal = await identities.find_linked('telegram', 'primary', '105')
    assert principal is not None
    assert principal.locale is None


async def test_a_user_carries_which_bindings_are_exclusive(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    user = await identities.create_user('alice', 'Alice')
    await identities.link(user.id, 'telegram', 'primary', '42')
    await identities.set_binding(user.id, 'muninn', 'user', 'alice')
    await identities.set_binding(
        user.id,
        'team',
        'library',
        'shared',
        is_exclusive=False,
    )

    for found in (
        await identities.find_user('alice'),
        await identities.find_user_by_id(user.id),
        await identities.find_linked('telegram', 'primary', '42'),
    ):
        assert found is not None
        assert found.exclusive_bindings == (('muninn', 'user'),)


async def test_bindings_and_their_exclusivity_come_from_one_query(
    session: AsyncSession,
) -> None:
    identities = repository(session)
    user = await identities.create_user('alice', 'Alice')
    await identities.link(user.id, 'telegram', 'primary', '42')
    statements = list[str]()

    def record(*args: object) -> None:
        statements.append(str(args[2]))

    connection = (await session.connection()).sync_connection
    assert connection is not None
    event.listen(connection, 'before_cursor_execute', record)
    for read in (
        identities.find_user_by_id(user.id),
        identities.find_linked('telegram', 'primary', '42'),
    ):
        statements.clear()
        assert await read is not None
        assert sum('FROM identity_binding' in item for item in statements) == 1
