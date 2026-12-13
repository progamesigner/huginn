import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import delete

from app.contracts.channels import DECISION_DONE, ChannelNotifierContract, SentMessage
from app.contracts.runs import ScheduledTurnContract
from app.core.config.registry import HuginnConfig
from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.sources.sqlalchemy import ConversationRecord
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import AnonymousPrincipal, LinkedPrincipal
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import (
    Choice,
    Interaction,
    InteractionSpec,
    ResponseInput,
)
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.services import InteractionService
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDManager
from lib.router import RouterContract
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.unit.app.features.messages.test_native_chat import make_config
from tests.unit.app.features.messages.test_push_messages import bound_key

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.fixture
async def setup(
    database_url: str,
) -> AsyncIterator[
    tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock]
]:
    database = DatabaseManager({None: database_url})
    account = uuid4()
    clock = FakeClock()
    notifier = AsyncMock(spec=ChannelNotifierContract)

    def sent(*_args: object, **_kwargs: object) -> SentMessage:
        return SentMessage(external_id=uuid4().hex)

    notifier.notify.side_effect = sent
    service = InteractionService(
        lambda: database,
        GUIDManager(),
        clock,
        lambda: notifier,
        logger=make_logger(),
        anchors=InteractionAnchorService(GUIDManager(), clock),
    )
    async with database.transaction() as session:
        session.add(
            UserRecord(
                id=account,
                handle=account.hex,
                display_name='Person',
                created_at=clock.now(),
                updated_at=clock.now(),
            ),
        )
    try:
        yield service, database, account, notifier, clock
    finally:
        async with database.transaction() as session:
            await session.execute(
                delete(ConversationRecord).where(
                    ConversationRecord.chat_id == str(account),
                ),
            )
            await session.execute(delete(UserRecord).where(UserRecord.id == account))
        await database.dispose()


async def question(
    service: InteractionService,
    account: UUID,
    **updates: str | bool | int | None,
) -> Interaction:
    spec = InteractionSpec(
        kind='ask_user',
        prompt='Continue?',
        account=account,
        agent='scout',
        choices=(Choice(label='Yes', value='yes'), Choice(label='No', value='no')),
    )
    interaction, sent = await service.create(
        'assistant',
        str(account),
        InteractionSpec.model_validate({**spec.model_dump(), **updates}),
    )
    assert sent
    return interaction


async def test_atomic_first_answer_and_keyboard(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, _database, account, notifier, _clock = setup
    interaction = await question(service, account)
    results = await asyncio.gather(
        *(
            service.resolve(
                interaction.id,
                account,
                ResponseInput(index=0),
                channel='assistant',
                chat=str(account),
                via='button',
            )
            for _ in range(8)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, Interaction) for result in results) == 1
    assert sum(isinstance(result, InteractionRefusedError) for result in results) == 7
    with pytest.raises(InteractionRefusedError, match='already answered'):
        await service.resolve(
            interaction.id,
            account,
            ResponseInput(index=1),
            channel='assistant',
            chat=str(account),
        )
    locked = notifier.set_actions.call_args.args[3]
    assert locked[0].label == '✓ Yes'
    assert locked[0].value == DECISION_DONE
    resolved = await service.get(interaction.id)
    assert resolved.resolved_by_account_id == account
    assert resolved.response is not None
    assert resolved.response.value == 'yes'
    assert (await service.consume(resolved)).status == 'consumed'


async def test_ownership_expiry_cancellation_and_supersession(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, _database, account, notifier, clock = setup
    first = await question(service, account)
    for answerer in (None, uuid4()):
        with pytest.raises(InteractionRefusedError):
            await service.resolve(
                first.id,
                answerer,
                ResponseInput(index=0),
                channel='assistant',
                chat=str(account),
            )
    second = await question(service, account, expires_in_s=1)
    assert (await service.get(first.id)).status == 'cancelled'
    with pytest.raises(InteractionRefusedError, match='cancelled'):
        await service.resolve(
            first.id,
            account,
            ResponseInput(index=0),
            channel='assistant',
            chat=str(account),
        )
    clock.advance(timedelta(seconds=1))
    with pytest.raises(InteractionRefusedError, match='expired'):
        await service.resolve(
            second.id,
            account,
            ResponseInput(index=0),
            channel='assistant',
            chat=str(account),
        )
    await service.sweep()
    assert (await service.get(second.id)).status == 'expired'
    assert notifier.set_actions.call_args.args[3][0].label == '⌛ Expired'
    third = await question(service, account)
    await service.cancel('assistant', str(account))
    assert (await service.get(third.id)).status == 'cancelled'


async def test_get_wait_wakes_across_service_instances(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, database, account, _notifier, clock = setup
    interaction = await question(service, account, agent=None)
    reader = InteractionService(
        lambda: database,
        GUIDManager(),
        clock,
        lambda: None,
        logger=make_logger(),
        anchors=InteractionAnchorService(GUIDManager(), clock),
    )
    waiting = asyncio.create_task(reader.get(interaction.id, 30))
    await asyncio.sleep(0.05)
    resolved = await service.resolve(
        interaction.id,
        account,
        ResponseInput(text='because'),
        channel='assistant',
        chat=str(account),
    )
    async with asyncio.timeout(1):
        assert (await waiting).status == 'resolved'
    assert (await service.consume(resolved)).status == 'resolved'
    pending = await question(service, account)
    assert (await service.get(pending.id, 0.01)).status == 'pending'
    from app.core.exceptions import InvalidRequestError

    with pytest.raises(InvalidRequestError):
        await service.get(pending.id, 31)


async def test_http_creation_authorization_continuation_and_push(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
) -> None:
    service, database, account, notifier, _clock = setup
    identities = AsyncMock(spec=IdentityResolutionServiceContract)
    identities.resolve.return_value = LinkedPrincipal(
        user_id=account,
        external_identity_id=uuid4(),
        handle=account.hex,
    )
    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.enabled = lambda: True
    turns.accepts = lambda _: True
    service.turns = lambda: turns
    application = build()
    configured_key = bound_key()
    assert configured_key.messages is not None
    key = configured_key.model_copy(
        update={
            'messages': configured_key.messages.model_copy(
                update={'chat': str(account)},
            ),
        },
    )
    with (
        application.use(DatabaseContract, database),
        application.use(HuginnConfig, make_config(key)),
        application.use(InteractionServiceContract, service),
        application.use(ChannelNotifierContract, notifier),
        application.use(IdentityResolutionServiceContract, identities),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app),
            base_url='http://huginn',
            headers={'Authorization': 'Bearer web-key', 'X-Huginn-User': 'person'},
        ) as client:
            body = {'kind': 'ask_user', 'prompt': 'Why?', 'agent': 'scout'}
            created = await client.post(
                '/v1/interactions',
                json=body,
                headers={'Idempotency-Key': account.hex},
            )
            assert created.status_code == 201, created.text
            identifier = created.json()['id']
            repeated = await client.post(
                '/v1/interactions',
                json=body,
                headers={'Idempotency-Key': account.hex},
            )
            assert repeated.status_code == 200
            assert repeated.json()['id'] == identifier
            mismatch = await client.post(
                '/v1/interactions',
                json={**body, 'prompt': 'Changed'},
                headers={'Idempotency-Key': account.hex},
            )
            assert mismatch.status_code == 422
            assert (
                await client.post(
                    '/v1/interactions',
                    json={**body, 'chat': 'elsewhere'},
                )
            ).status_code == 403
            identities.resolve.return_value = AnonymousPrincipal(
                provider='http',
                realm='web',
                external_user_id='unlinked',
            )
            assert (
                await client.post(
                    f'/v1/interactions/{identifier}/respond',
                    json={'text': 'yes'},
                )
            ).status_code == 409
            turns.run.assert_not_awaited()
            identities.resolve.return_value = LinkedPrincipal(
                user_id=account,
                external_identity_id=uuid4(),
                handle=account.hex,
            )
            answered = await client.post(
                f'/v1/interactions/{identifier}/respond',
                json={'text': 'yes'},
            )
            assert answered.status_code == 200, answered.text
            assert answered.json()['status'] == 'consumed'
            turns.run.assert_awaited_once()
            assert turns.run.call_args.args[3] == '[Answer to "Why?": yes]'
            pushed = await client.post(
                '/v1/messages',
                json={
                    'text': 'Choose',
                    'actions': [{'kind': 'decision', 'label': 'Yes', 'value': 'yes'}],
                },
            )
            assert pushed.status_code == 201, pushed.text
            assert (
                notifier.notify.call_args.kwargs['options']
                .actions[0]
                .value.startswith('i:')
            )
