from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

from app.features.identities.entities import LinkedPrincipal
from app.features.identities.management import IdentityManagementService


async def test_invalid_display_name_is_audited_without_changing_settings() -> None:
    database = MagicMock()
    database.transaction.return_value.__aenter__ = AsyncMock()
    database.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    repository = MagicMock()
    repository.update_settings = AsyncMock()
    repository.record_audit = AsyncMock()
    management = IdentityManagementService(
        database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )
    with (
        patch(
            'app.features.identities.management.IdentityRepository',
            return_value=repository,
        ),
        pytest.raises(ValueError, match='display name'),
    ):
        await management.display_name('telegram', 'primary', '42', '   ')
    repository.update_settings.assert_not_awaited()
    repository.record_audit.assert_awaited_once()
    call = repository.record_audit.await_args
    assert call is not None
    assert call.args[0] == 'display_name_failed'


async def test_settings_return_the_updated_principal_and_preserve_display_name_audit() -> (
    None
):
    database = MagicMock()
    database.transaction.return_value.__aenter__ = AsyncMock()
    database.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    principal = LinkedPrincipal(
        user_id=UUID(int=1),
        external_identity_id=UUID(int=2),
        handle='alice',
        display_name='Updated',
        locale='ja',
        time_zone='Asia/Tokyo',
    )
    repository = MagicMock()
    repository.update_settings = AsyncMock(return_value=principal)
    repository.record_audit = AsyncMock()
    management = IdentityManagementService(
        database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )
    with patch(
        'app.features.identities.management.IdentityRepository',
        return_value=repository,
    ):
        updated = await management.update_settings(
            'telegram',
            'primary',
            '42',
            display_name='Updated',
        )
    assert updated is principal
    database.transaction.assert_called_once_with()
    call = repository.record_audit.await_args
    assert call is not None
    assert call.args[0] == 'display_name_updated'


@pytest.mark.parametrize('unlinked', [False, True])
async def test_invalid_settings_and_unlinked_accounts_have_distinct_typed_reasons(
    unlinked: bool,
) -> None:
    from app.features.identities.exceptions import IdentitySettingsError

    database = MagicMock()
    database.transaction.return_value.__aenter__ = AsyncMock()
    database.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
    repository = MagicMock()
    repository.update_settings = AsyncMock(
        side_effect=IdentitySettingsError('unlinked'),
    )
    repository.record_audit = AsyncMock()
    management = IdentityManagementService(
        database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )
    with (
        patch(
            'app.features.identities.management.IdentityRepository',
            return_value=repository,
        ),
        pytest.raises(IdentitySettingsError) as caught,
    ):
        await management.update_settings(
            'telegram',
            'primary',
            '42',
            locale='ja' if unlinked else 'fr',
        )
    assert caught.value.reason == ('unlinked' if unlinked else 'invalid_settings')
    if not unlinked:
        repository.update_settings.assert_not_awaited()
    call = repository.record_audit.await_args
    assert call is not None
    assert call.kwargs['metadata']['reason'] == caught.value.reason


@pytest.mark.parametrize('failed', [False, True])
async def test_locale_update_refreshes_menus_after_commit_without_rolling_back(
    failed: bool,
) -> None:
    from app.features.identities.contracts import IdentityMenuRefreshServiceContract

    principal = LinkedPrincipal(
        user_id=UUID(int=1),
        external_identity_id=UUID(int=2),
        handle='alice',
        locale='ja',
    )
    database, repository = MagicMock(), MagicMock()
    exited = False

    async def leave(*_args: object) -> None:
        nonlocal exited
        exited = True

    database.transaction.return_value.__aenter__ = AsyncMock()
    database.transaction.return_value.__aexit__ = AsyncMock(side_effect=leave)
    repository.update_settings = AsyncMock(return_value=principal)
    repository.record_audit = AsyncMock()
    refresh = AsyncMock(spec=IdentityMenuRefreshServiceContract)

    async def update(account: UUID) -> None:
        assert exited
        assert account == principal.user_id
        if failed:
            raise RuntimeError('network unavailable')

    refresh.refresh_account.side_effect = update
    management = IdentityManagementService(
        database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        menus=lambda: refresh,
    )
    with patch(
        'app.features.identities.management.IdentityRepository',
        return_value=repository,
    ):
        assert (
            await management.update_settings('http', 'web', 'alice', locale='ja')
            == principal
        )
    refresh.refresh_account.assert_awaited_once_with(principal.user_id)
    assert database.transaction.call_count == 1
