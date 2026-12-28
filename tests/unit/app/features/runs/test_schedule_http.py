from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.contracts.auth import ApiClient
from app.features.runs.schedule_http import ScheduleHTTP
from app.features.runs.schedule_schemas import CreateSchedule, PatchSchedule


@pytest.mark.parametrize(
    'value',
    [
        {},
        {'at': '2030-01-01T00:00:00'},
        {'at': '2030-01-01T00:00:00Z', 'rrule': 'FREQ=DAILY'},
        {'cron': '* * * * *', 'rrule': 'FREQ=DAILY'},
    ],
)
def test_schedules_require_one_recurrence_and_an_aware_time(
    value: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        CreateSchedule.model_validate(
            {'agent': 'scout', 'prompt': 'hello', 'timezone': 'UTC', **value},
        )


def test_schedule_patches_are_partial_and_reject_null_or_empty_changes() -> None:
    for value in ({}, {'prompt': None}, {'timezone': None}, {'author': 'forged'}):
        with pytest.raises(ValidationError):
            PatchSchedule.model_validate(value)
    patch = PatchSchedule.model_validate({'prompt': 'updated'})
    assert patch.model_fields_set == {'prompt'}
    assert (
        CreateSchedule(
            agent='scout',
            prompt='hello',
            timezone='UTC',
            at=datetime(2030, 1, 1, tzinfo=UTC),
        ).at
        is not None
    )


@pytest.mark.parametrize(
    ('method', 'path', 'body', 'status'),
    [
        ('get', '/v1/schedules', None, 200),
        (
            'post',
            '/v1/schedules',
            {
                'agent': 'scout',
                'prompt': 'hello',
                'timezone': 'UTC',
                'rrule': 'FREQ=DAILY',
            },
            201,
        ),
        (
            'patch',
            '/v1/schedules/00000000-0000-0000-0000-000000000001',
            {'prompt': 'updated'},
            200,
        ),
        ('delete', '/v1/schedules/00000000-0000-0000-0000-000000000001', None, 204),
    ],
)
async def test_schedule_routes_validate_auth_and_dispatch(
    method: str,
    path: str,
    body: dict[str, str] | None,
    status: int,
) -> None:
    from unittest.mock import AsyncMock
    from uuid import UUID

    import httpx2
    from fastapi import FastAPI

    from app.core.config.registry import HuginnConfig
    from app.core.schema import Collection
    from app.core.targets import TargetRequest
    from app.features.runs.schedule_http import ScheduleHTTP
    from app.features.runs.schedule_schemas import ScheduleView
    from bin.server import build
    from lib.router import RouterContract
    from tests.helpers.http_api import api_key, make_config

    http = AsyncMock(spec=ScheduleHTTP)
    view = ScheduleView(
        id=UUID(int=1),
        target=TargetRequest(channel='http', chat='private'),
        agent='scout',
        prompt='hello',
        rrule='FREQ=DAILY',
        timezone='UTC',
        status='active',
        next_run_at=None,
        executor=None,
        kind='turn',
        timeout_s=1800,
        max_attempts=2,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    http.create.return_value = view
    http.patch.return_value = view
    http.listing.return_value = Collection(data=[view], next_cursor=None)
    application = build()
    with (
        application.use(ScheduleHTTP, http),
        application.use(HuginnConfig, make_config(api_key())),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url='http://huginn',
        ) as client:
            denied = await client.request(method, path, json=body)
            assert denied.status_code == 401
            response = await client.request(
                method,
                path,
                json=body,
                headers={'Authorization': 'Bearer web-key'},
            )
            assert response.status_code == status, response.text
            if method == 'post':
                assert response.headers['Location'] == f'/v1/schedules/{view.id}'
            if method == 'get':
                assert response.json()['next_cursor'] is None
                assert len(response.json()['data']) == 1


def test_bound_schedule_target_keeps_its_external_channel_name() -> None:
    from uuid import uuid4

    from app.contracts.auth import ApiClient, ApiMessageTarget
    from app.features.runs.schedule_http import ScheduleHTTP
    from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord

    row = TriggerScheduleRecord(
        id=uuid4(),
        agent='scout',
        prompt='hello',
        rrule='FREQ=DAILY',
        time_zone='UTC',
        status='active',
        kind='turn',
        timeout_s=1800,
        max_attempts=2,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    client = ApiClient(
        key='bot',
        agents=frozenset({'scout'}),
        messages=ApiMessageTarget('bot', 'private'),
    )
    assert ScheduleHTTP.view(row, 'bot', 'private', client).target.channel == 'bot'


@pytest.mark.parametrize(
    ('executor', 'kind', 'expected'),
    [
        (None, None, 'turn'),
        ('box/codex/main', None, 'prompt'),
        ('box/codex/main', 'review', 'review'),
        ('box/codex/main', 'turn', 'turn'),
    ],
)
def test_schedule_kind_defaults_follow_executor(
    executor: str | None,
    kind: str | None,
    expected: str,
) -> None:
    values = {
        'agent': 'scout',
        'prompt': 'hello',
        'rrule': 'FREQ=DAILY',
        'executor': executor,
    }
    if kind is not None:
        values['kind'] = kind
    assert CreateSchedule.model_validate(values).kind == expected


@pytest.fixture
def schedule_http() -> tuple[ScheduleHTTP, AsyncMock, ApiClient]:
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from app.contracts.auth import ApiClient
    from app.core.config.registry import HuginnConfig
    from app.features.runs.schedule_http import ScheduleHTTP
    from app.features.runs.schedules import ScheduleService
    from lib.guid import GUIDManager
    from tests.helpers.clock import FakeClock

    database = MagicMock()
    session = AsyncMock()
    database.transaction.return_value.__aenter__.return_value = session
    config, clock, guid = HuginnConfig(sections={}), FakeClock(), GUIDManager()
    http = ScheduleHTTP(
        database,
        guid,
        clock,
        config,
        ScheduleService(database, guid, clock, config),
        MagicMock(),
    )
    caller = ApiClient(
        key=uuid4().hex,
        agents=frozenset({'scout'}),
        run_executors=frozenset(),
    )
    return http, session, caller


@pytest.mark.parametrize('hidden', [False, True])
def test_disallowed_schedule_agent_uses_acl_error_unless_hidden(
    schedule_http: tuple[ScheduleHTTP, AsyncMock, ApiClient],
    hidden: bool,
) -> None:
    from app.features.messages.exceptions import ForbiddenAgentError
    from app.features.runs.exceptions import RunNotFoundError

    http, _, caller = schedule_http
    with pytest.raises(RunNotFoundError if hidden else ForbiddenAgentError):
        http.check(caller, 'admin', None, hidden=hidden)


async def test_external_schedule_listing_requires_chat(
    schedule_http: tuple[ScheduleHTTP, AsyncMock, ApiClient],
) -> None:
    from unittest.mock import MagicMock

    from app.core.exceptions import InvalidRequestError
    from app.core.targets import TargetScope

    http, session, caller = schedule_http
    http.scope = MagicMock(
        return_value=TargetScope(caller, frozenset({'telegram_main'})),
    )
    with pytest.raises(InvalidRequestError, match='External target requires chat'):
        await http.listing(caller, 'telegram_main', None, None, None, 20)
    session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ('changes', 'status', 'expected_status', 'expected_count'),
    [
        ({'timezone': 'Asia/Taipei'}, 'active', 'active', 1),
        ({'timezone': 'Invalid/Zone'}, 'active', 'active', 1),
        ({'timezone': 'Asia/Taipei'}, 'completed', 'completed', 1),
        ({'at': '2031-01-01T08:00:00Z'}, 'completed', 'active', 0),
        ({'rrule': 'FREQ=DAILY'}, 'completed', 'active', 0),
        ({'cron': '0 9 * * *'}, 'completed', 'active', 0),
        ({'prompt': 'updated'}, 'completed', 'completed', 1),
        ({'at': '2031-01-01T08:00:00Z'}, 'paused', 'paused', 1),
        ({'prompt': 'updated'}, 'paused', 'paused', 1),
        ({'status': 'paused'}, 'active', 'paused', 1),
        ({'status': 'active'}, 'paused', 'active', 1),
        ({'cron': '0 9 * * *', 'status': 'active'}, 'paused', 'active', 1),
    ],
)
async def test_schedule_patch_preserves_timing_and_reactivates_explicit_reschedules(
    schedule_http: tuple[ScheduleHTTP, AsyncMock, ApiClient],
    changes: dict[str, str],
    status: str,
    expected_status: str,
    expected_count: int,
) -> None:
    from unittest.mock import AsyncMock, patch
    from uuid import uuid4

    from app.core.channels import conversation_channel
    from app.features.conversations.providers import ConversationRecord
    from app.features.runs.exceptions import InvalidRunError
    from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord
    from tests.helpers.records import mapped_tables

    mapped_tables()
    http, _, caller = schedule_http
    at = datetime(2030, 1, 1, 8, tzinfo=UTC)
    chat = ConversationRecord(
        id=uuid4(),
        channel=conversation_channel(caller),
        chat_id='private',
    )
    row = TriggerScheduleRecord(
        id=uuid4(),
        chat_id=chat.id,
        agent='scout',
        prompt='once',
        time_zone='UTC',
        rrule='FREQ=DAILY;COUNT=1',
        dtstart_at=at,
        next_run_at=at if status == 'active' else None,
        status=status,
        run_count=1,
        executor=None,
        kind='turn',
        timeout_s=1800,
        max_attempts=2,
        created_at=http.clock.now(),
    )
    http.record = AsyncMock(return_value=(row, chat))
    if changes.get('timezone') == 'Invalid/Zone':
        with pytest.raises(InvalidRunError, match='Invalid timezone'):
            await http.patch(row.id, PatchSchedule.model_validate(changes), caller)
        return
    with patch(
        'app.features.runs.schedule_http.upsert_conversation',
        new=AsyncMock(return_value=chat.id),
    ):
        saved = await http.patch(row.id, PatchSchedule.model_validate(changes), caller)
    assert row.status == expected_status
    assert row.run_count == expected_count
    assert saved.status == expected_status
    if expected_status == 'paused':
        assert saved.next_run_at is None
    elif set(changes) == {'timezone'} or set(changes) == {'prompt'}:
        assert row.dtstart_at == at
        assert saved.next_run_at == (at if status == 'active' else None)
    else:
        assert saved.next_run_at is not None
        assert saved.next_run_at > http.clock.now()


async def test_schedule_record_locks_parent_before_child(
    schedule_http: tuple[ScheduleHTTP, AsyncMock, ApiClient],
) -> None:
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from sqlalchemy.dialects import postgresql

    from app.core.channels import conversation_channel
    from app.features.conversations.providers import ConversationRecord
    from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord
    from tests.helpers.records import mapped_tables

    mapped_tables()
    http, session, caller = schedule_http
    chat = ConversationRecord(
        id=uuid4(),
        channel=conversation_channel(caller),
        chat_id='private',
    )
    row = TriggerScheduleRecord(
        id=uuid4(),
        chat_id=chat.id,
        agent='scout',
        executor=None,
    )
    session.scalar.side_effect = [chat.id, row]
    session.scalars = AsyncMock(return_value=[chat.id])
    session.get.return_value = chat
    await http.record(session, row.id, caller)
    queries = [
        str(call.args[0].compile(dialect=postgresql.dialect()))
        for call in session.mock_calls
        if call[0] in {'scalar', 'scalars'}
    ]
    locks = [query for query in queries if 'FOR ' in query]
    assert len(locks) == 2
    assert 'FROM chat' in locks[0]
    assert 'FROM trigger_schedule' in locks[1]
    assert session.scalar.call_args.args[0].get_execution_options()['populate_existing']


async def test_schedule_deleted_before_parent_lock_is_not_found(
    schedule_http: tuple[ScheduleHTTP, AsyncMock, ApiClient],
) -> None:
    from uuid import uuid4

    from app.features.runs.exceptions import RunNotFoundError

    http, session, caller = schedule_http
    session.scalar.return_value = uuid4()
    session.scalars = AsyncMock(return_value=[])
    with pytest.raises(RunNotFoundError):
        await http.record(session, uuid4(), caller)
