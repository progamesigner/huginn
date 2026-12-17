from collections.abc import Callable
from datetime import timedelta
from typing import override

from pydantic import JsonValue, ValidationError

from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import create_logger
from lib.result import Ok, Result
from lib.temporal import ClockContract

from .contracts import (
    IdentityManagementServiceContract,
    IdentityMenuRefreshServiceContract,
    IdentityTargetServiceContract,
)
from .entities import IdentitySettingsPatch, IssuedIdentityLinkInvite, LinkedPrincipal
from .exceptions import IdentitySettingsError, InvalidIdentityLinkError
from .registration import RegistrationService
from .repositories import IdentityRepository
from .services import IdentityLinkingService
from .tokens import IdentityTokenCodec


class IdentityManagementService(IdentityManagementServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        tokens: IdentityTokenCodec,
        targets: IdentityTargetServiceContract,
        *,
        menus: Callable[[], IdentityMenuRefreshServiceContract | None] = lambda: None,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock
        self.tokens = tokens
        self.targets = targets
        self.menus = menus
        self.logger = create_logger(__name__)

    @override
    async def register(
        self,
        credential: str,
        provider: str,
        realm: str,
        external: str,
    ) -> Result[LinkedPrincipal | None, InvalidIdentityLinkError]:
        async with self.database.transaction() as session:
            repo = IdentityRepository(session, self.guid, self.clock)
            staged = await RegistrationService(repo, self.tokens).stage(
                credential,
                provider,
                realm,
                external,
            )
            if not isinstance(staged, Ok):
                await self._failure(
                    repo,
                    'registration_failed',
                    provider,
                    realm,
                    external,
                    staged.error.reason,
                )
                return staged
            if isinstance(staged.value, LinkedPrincipal):
                return Ok(staged.value)
            if staged.value:
                return Ok(None)
            linked = await IdentityLinkingService(
                repo,
                self.tokens,
                self.clock,
            ).complete(
                credential,
                provider,
                realm,
                external,
            )
            if not isinstance(linked, Ok):
                await self._failure(
                    repo,
                    'link_failed',
                    provider,
                    realm,
                    external,
                    linked.error.reason,
                )
                return linked
            principal = await repo.find_linked(provider, realm, external)
            if principal is None:
                raise LookupError('identity transaction lost its record')
            return Ok(principal)

    @override
    async def claim(
        self,
        provider: str,
        realm: str,
        external: str,
        handle: str,
        *,
        credential: str | None = None,
        display_name: str | None = None,
    ) -> Result[LinkedPrincipal, InvalidIdentityLinkError]:
        async with self.database.transaction() as session:
            repo = IdentityRepository(session, self.guid, self.clock)
            claimed = await RegistrationService(repo, self.tokens).claim(
                provider,
                realm,
                external,
                handle,
                credential=credential,
                display_name=display_name,
            )
            if not isinstance(claimed, Ok):
                await self._failure(
                    repo,
                    'registration_failed',
                    provider,
                    realm,
                    external,
                    claimed.error.reason,
                )
            return claimed

    @override
    async def invite(
        self,
        provider: str,
        realm: str,
        external: str,
        target: str,
    ) -> IssuedIdentityLinkInvite:
        async with self.database.transaction() as session:
            repo = IdentityRepository(session, self.guid, self.clock)
            try:
                principal = await repo.find_linked(provider, realm, external)
                if principal is None:
                    raise ValueError(
                        'link your account before inviting another channel',
                    )
                target_provider, target_realm = self.targets.resolve(target)
                return await IdentityLinkingService(
                    repo,
                    self.tokens,
                    self.clock,
                ).issue_invite(
                    principal.user_id,
                    target_provider,
                    target_realm,
                    timedelta(minutes=10),
                    principal.stable_key,
                )
            except ValueError:
                await self._failure(
                    repo,
                    'invite_failed',
                    provider,
                    realm,
                    external,
                    'invalid_target_or_identity',
                )
        raise ValueError('link your account and choose a configured target')

    @override
    async def update_settings(
        self,
        provider: str,
        realm: str,
        external: str,
        **settings: str | None,
    ) -> LinkedPrincipal:
        principal = None
        display_only = set(settings) == {'display_name'}
        event = 'display_name' if display_only else 'settings'
        async with self.database.transaction() as session:
            repo = IdentityRepository(session, self.guid, self.clock)
            try:
                patch = IdentitySettingsPatch.model_validate(settings)
                principal = await repo.update_settings(provider, realm, external, patch)
            except ValidationError:
                failure = IdentitySettingsError('invalid_settings')
            except IdentitySettingsError as error:
                failure = error
            else:
                await repo.record_audit(
                    f'{event}_updated',
                    provider,
                    realm,
                    user_id=principal.user_id,
                    metadata={
                        'fields': list[JsonValue](sorted(patch.model_fields_set)),
                    },
                )
                failure = None
            if failure is not None:
                await self._failure(
                    repo,
                    f'{event}_failed',
                    provider,
                    realm,
                    external,
                    failure.reason,
                )
        if failure is not None:
            raise failure
        if principal is None:
            raise LookupError('Identity update returned no principal')
        if 'locale' in settings:
            try:
                refresh = self.menus()
                if refresh is not None:
                    await refresh.refresh_account(principal.user_id)
            except Exception as error:
                self.logger.exception(
                    'Could not refresh identity menus: %s',
                    type(error).__name__,
                )
        return principal

    @override
    async def display_name(
        self,
        provider: str,
        realm: str,
        external: str,
        name: str,
    ) -> None:
        await self.update_settings(provider, realm, external, display_name=name)

    async def _failure(
        self,
        repo: IdentityRepository,
        event: str,
        provider: str,
        realm: str,
        external: str,
        reason: str,
    ) -> None:
        await repo.record_audit(
            event,
            provider,
            realm,
            metadata={
                'external_user_id': external,
                'reason': reason,
            },
        )
