import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Annotated

from sqlalchemy.exc import IntegrityError

from lib.command import Argument, Exit, Option, Typer, echo, resolve
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract, parse_duration

from .repositories import IdentityRepository
from .services import IdentityLinkingService
from .tokens import IdentityTokenCodec
from .validation import validate_binding

cli = Typer(no_args_is_help=True, help='Manage canonical users and identity links.')
users = Typer(no_args_is_help=True, help='Manage canonical users.')
cli.add_typer(users, name='user')
bindings = Typer(no_args_is_help=True, help='Manage per-service identity bindings.')
cli.add_typer(bindings, name='binding')


def _ttl(value: str) -> timedelta:
    try:
        return parse_duration(value)
    except ValueError as error:
        raise ValueError(
            'ttl must be a positive duration such as 10m, 1h, or 1d',
        ) from error


def _linking(repository: IdentityRepository) -> IdentityLinkingService:
    return IdentityLinkingService(
        repository,
        resolve(IdentityTokenCodec),
        resolve(ClockContract),
    )


def _run[T](
    operation: Callable[[IdentityRepository], Awaitable[T]],
) -> T:
    async def execute() -> T:
        async with resolve(DatabaseContract).transaction() as transaction:
            return await operation(
                IdentityRepository(
                    transaction,
                    resolve(GUIDContract),
                    resolve(ClockContract),
                ),
            )

    return asyncio.run(execute())


@users.command('create')
def create_user(
    handle: Annotated[str, Argument(help='Globally unique canonical handle.')],
    display_name: Annotated[str, Argument(help='User-facing display name.')],
) -> None:
    async def create(repository: IdentityRepository) -> None:
        user = await repository.create_user(
            handle,
            display_name,
        )
        echo(f'Created {user.handle} ({user.id})')

    try:
        _run(create)
    except (IntegrityError, ValueError) as error:
        echo(f'Could not create user {handle!r}.', err=True)
        raise Exit(1) from error


@cli.command('invite')
def invite(
    user: Annotated[str, Argument(help='Canonical user handle.')],
    provider: Annotated[str, Argument(help='Identity provider.')],
    realm: Annotated[str, Argument(help='Stable provider realm key.')],
    ttl: Annotated[str, Argument(help='Validity duration, for example 10m.')],
    created_by: Annotated[str, Argument(help='Operator issuing the invite.')],
    bot_username: str | None = None,
) -> None:
    try:
        lifetime = _ttl(ttl)
    except ValueError as error:
        echo(str(error), err=True)
        raise Exit(1) from error

    async def issue(repository: IdentityRepository) -> None:
        target = await repository.find_user(user)
        if target is None:
            raise LookupError('canonical user not found')
        issued = await _linking(repository).issue_invite(
            target.id,
            provider,
            realm,
            lifetime,
            created_by,
        )
        payload = f'link_{issued.token}'
        if bot_username is not None:
            bot = bot_username.removeprefix('@')
            echo(f'Deep link: https://t.me/{bot}?start={payload}')
        else:
            echo(f'Deep-link payload: {payload}')
        echo(f'Short code: {issued.short_code}')
        echo(f'Expires at: {issued.expires_at.isoformat()}')

    try:
        _run(issue)
    except LookupError as error:
        echo(f'User {user!r} was not found.', err=True)
        raise Exit(1) from error


@cli.command('list')
def list_identities(
    user: Annotated[str, Argument(help='Canonical user handle.')],
) -> None:
    async def list_for_user(repository: IdentityRepository) -> None:
        target = await repository.find_user(user)
        if target is None:
            raise LookupError('canonical user not found')
        identities = await repository.list_external(target.id)
        if not identities:
            echo('No linked identities.')
            return
        for identity in identities:
            echo(
                f'{identity.id} {identity.provider} {identity.realm} '
                f'{identity.external_user_id}',
            )

    try:
        _run(list_for_user)
    except LookupError as error:
        echo(f'User {user!r} was not found.', err=True)
        raise Exit(1) from error


@cli.command('unlink')
def unlink(
    provider: Annotated[str, Argument(help='Identity provider.')],
    realm: Annotated[str, Argument(help='Stable provider realm key.')],
    external_user_id: Annotated[str, Argument(help='Provider user identifier.')],
) -> None:
    async def remove(repository: IdentityRepository) -> None:
        identity = await repository.find_external(
            provider,
            realm,
            external_user_id,
        )
        if identity is None:
            raise LookupError('external identity not found')
        if not await _linking(repository).unlink(identity):
            raise LookupError('external identity not found')
        echo(f'Unlinked {provider}/{realm}/{external_user_id}.')

    try:
        _run(remove)
    except LookupError as error:
        echo('Linked identity was not found.', err=True)
        raise Exit(1) from error


@cli.command('registration-invite')
def registration_invite(
    target: Annotated[str, Argument(help='Configured channel or http:<API key name>.')],
    created_by: Annotated[str, Argument(help='Operator authorizing memory ownership.')],
    new_user: str | None = None,
    existing_scope: str | None = None,
    ttl: str = '10m',
    confirm_new_scope: bool = False,
) -> None:
    from .contracts import IdentityTargetServiceContract
    from .registration import RegistrationService

    async def issue(repository: IdentityRepository) -> str | None:
        try:
            if new_user is not None and not confirm_new_scope:
                raise ValueError(
                    'verify this scope is unused in Muninn, then pass --confirm-new-scope',
                )
            provider, realm = resolve(IdentityTargetServiceContract).resolve(target)
            issued = await RegistrationService(
                repository,
                resolve(IdentityTokenCodec),
            ).issue(
                provider,
                realm,
                _ttl(ttl),
                created_by,
                new_user=new_user,
                existing_scope=existing_scope,
            )
        except ValueError as error:
            await repository.record_audit(
                'registration_invite_failed',
                'operator',
                target,
                metadata={'created_by': created_by, 'reason': str(error)},
            )
            return str(error)
        echo(f'Invite ID: {issued.invite_id}')
        echo(f'Deep-link payload: register_{issued.token}')
        echo(f'Short code: {issued.short_code}')
        echo(f'Expires at: {issued.expires_at.isoformat()}')
        return None

    failure = _run(issue)
    if failure is not None:
        echo(failure, err=True)
        raise Exit(1)


@cli.command('revoke')
def revoke_invite(
    invite_id: Annotated[str, Argument(help='Invite UUID from the identity audit.')],
) -> None:
    from uuid import UUID

    async def revoke(repository: IdentityRepository) -> None:
        changed = await _linking(repository).revoke(UUID(invite_id))
        echo('Revoked.' if changed else 'No active invite found.')

    try:
        _run(revoke)
    except ValueError as error:
        echo('Invalid invite UUID.', err=True)
        raise Exit(1) from error


@bindings.command('set')
def set_binding(
    user: Annotated[str, Argument(help='Canonical user handle.')],
    service: Annotated[str, Argument(help='Service name, for example gna.')],
    key: Annotated[str, Argument(help='Scope key within the service.')],
    value: Annotated[str, Argument(help='Scope value the user is bound to.')],
    approved_by: Annotated[str, Option('--approved-by', help='Approving operator.')],
    exclusive: Annotated[
        bool,
        Option(
            '--exclusive/--shared',
            help='Exclusive values cannot be held by any other user.',
        ),
    ] = True,
) -> None:
    async def apply(repository: IdentityRepository) -> None:
        validate_binding(service, key, value)
        await repository.namespace_lock()
        target = await repository.find_user(user)
        if target is None:
            raise LookupError('canonical user not found')
        if service == 'muninn' and key == 'user':
            # NOTE: an unbound user's memory scope falls back to their handle
            owner = await repository.find_user(value)
            if owner is not None and owner.id != target.id:
                raise ValueError(f'{value!r} is the handle of another user')
            if await repository.namespace_reserved({value}):
                raise ValueError('memory scope is reserved by an invitation')
        for holder, held_exclusively in await repository.binding_holders(
            service,
            key,
            value,
        ):
            if holder != target.id and (exclusive or held_exclusively):
                raise ValueError(f'another user already holds {service}.{key}={value}')
        previous = next(
            (
                binding.scope_value
                for binding in await repository.bindings(target.id, service)
                if binding.scope_key == key
            ),
            None,
        )
        await repository.set_binding(
            target.id,
            service,
            key,
            value,
            is_exclusive=exclusive,
            approved_by=approved_by,
        )
        await repository.record_audit(
            'binding_set',
            'operator',
            service,
            user_id=target.id,
            metadata={
                'scope_key': key,
                'scope_value': value,
                'previous_value': previous,
                'is_exclusive': exclusive,
                'approved_by': approved_by,
            },
        )
        mode = 'exclusive' if exclusive else 'shared'
        echo(f'Bound {target.handle} {service}.{key}={value} ({mode}).')

    try:
        _run(apply)
    except LookupError as error:
        echo(f'User {user!r} was not found.', err=True)
        raise Exit(1) from error
    except ValueError as error:
        echo(str(error), err=True)
        raise Exit(1) from error
    except IntegrityError as error:
        echo(f'{service}.{key}={value} conflicts with another binding.', err=True)
        raise Exit(1) from error


@bindings.command('list')
def list_bindings(
    user: Annotated[str | None, Option('--user', help='Only this user.')] = None,
    service: Annotated[
        str | None,
        Option('--service', help='Only this service.'),
    ] = None,
) -> None:
    async def show(repository: IdentityRepository) -> None:
        account = None
        if user is not None:
            target = await repository.find_user(user)
            if target is None:
                raise LookupError('canonical user not found')
            account = target.id
        found = await repository.bindings(account, service)
        if not found:
            echo('No bindings.')
            return
        for binding in found:
            mode = 'exclusive' if binding.is_exclusive else 'shared'
            echo(
                f'{binding.handle} {binding.service}.{binding.scope_key}='
                f'{binding.scope_value} {mode} approved_by={binding.approved_by}',
            )

    try:
        _run(show)
    except LookupError as error:
        echo(f'User {user!r} was not found.', err=True)
        raise Exit(1) from error


@bindings.command('remove')
def remove_binding(
    user: Annotated[str, Argument(help='Canonical user handle.')],
    service: Annotated[str, Argument(help='Service name.')],
    key: Annotated[str, Argument(help='Scope key within the service.')],
    removed_by: Annotated[str, Option('--removed-by', help='Removing operator.')],
) -> None:
    async def remove(repository: IdentityRepository) -> None:
        target = await repository.find_user(user)
        if target is None:
            raise LookupError('canonical user not found')
        previous = await repository.remove_binding(target.id, service, key)
        if previous is None:
            raise LookupError('binding not found')
        await repository.record_audit(
            'binding_removed',
            'operator',
            service,
            user_id=target.id,
            metadata={
                'scope_key': key,
                'previous_value': previous,
                'removed_by': removed_by,
            },
        )
        echo(f'Removed {target.handle} {service}.{key} (was {previous}).')

    try:
        _run(remove)
    except LookupError as error:
        echo(f'No {service}.{key} binding found for {user!r}.', err=True)
        raise Exit(1) from error
