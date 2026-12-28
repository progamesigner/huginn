"""A stored account is read again before anything made with it runs."""

from typing import override
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest

from app.contracts.runs import RunClaim, RunOrigin
from app.features.agents.config import AGENTS, AgentConfig, AgentConfigList
from app.features.agents.contracts import ToolSource
from app.features.agents.entities import TurnScope
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import Principal, User
from app.features.identities.exceptions import IdentityUnavailableError
from app.features.mcp.worker import WorkerTools
from app.features.tools.schedules.runner import ScheduledTurnRunner
from app.features.triggers.repositories.deliveries import ClaimedDelivery
from app.features.triggers.services import TriggerTurns


class Identities(IdentityResolutionServiceContract):
    def __init__(self, *users: User) -> None:
        self.users = {user.id: user for user in users}

    @override
    async def resolve(
        self,
        provider: str,
        realm: str,
        external_user_id: str,
    ) -> Principal:
        raise NotImplementedError

    @override
    async def find_by_id(self, id: UUID) -> User | None:
        return self.users.get(id)


def _user(library: str, *, exclusive: bool = True) -> User:
    return User(
        id=UUID(int=1),
        handle='alice',
        display_name='Alice',
        memory_scope=library,
        bindings=(('muninn', 'user', library),),
        exclusive_bindings=(('muninn', 'user'),) if exclusive else (),
    )


def _origin(account: str | None) -> RunOrigin:
    return RunOrigin(
        agent='scout',
        actor='u',
        channel='tg',
        chat='42',
        account=account,
        handle='old',
        memory_scope='old',
        bindings=(('muninn', 'user', 'old'),),
    )


class Seen(ToolSource):
    def __init__(self) -> None:
        self.scopes = list[TurnScope]()

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> MagicMock:
        self.scopes.append(scope)
        return MagicMock(tools=())


def _worker(identities: Identities | None) -> tuple[WorkerTools, Seen]:
    seen = Seen()
    config = MagicMock()
    config.section = {
        AGENTS: AgentConfigList({'scout': AgentConfig(description='d', use=('p/m',))}),
    }.__getitem__
    return WorkerTools(
        lambda: (seen,),
        lambda: config,
        identities=lambda: identities,
    ), seen


async def test_worker_tools_follow_the_identity_and_not_the_origin() -> None:
    identities = Identities(_user('new'))
    worker, seen = _worker(identities)
    origin = _origin(str(UUID(int=1)))
    await worker.list(origin)
    identities.users[UUID(int=1)] = _user('new', exclusive=False)
    await worker.list(origin)

    assert [scope.memory_scope for scope in seen.scopes] == ['new', 'new']
    assert [scope.exclusive_bindings for scope in seen.scopes] == [
        (('muninn', 'user'),),
        (),
    ]


@pytest.mark.parametrize('identities', [None, Identities()])
async def test_an_unreadable_account_lends_no_tools(
    identities: Identities | None,
) -> None:
    worker, seen = _worker(identities)
    with pytest.raises(IdentityUnavailableError, match='cannot be read'):
        await worker.list(_origin(str(uuid4())))
    assert not seen.scopes


@pytest.mark.parametrize('identities', [None, Identities()])
async def test_a_schedule_of_an_unreadable_account_does_not_run(
    identities: Identities | None,
) -> None:
    turns = MagicMock()
    turns.handle = AsyncMock()
    runner = ScheduledTurnRunner(
        MagicMock(),
        lambda: turns,
        runs=MagicMock,
        identities=lambda: identities,
    )
    with pytest.raises(IdentityUnavailableError):
        await runner.answer(
            RunClaim(run=UUID(int=1), number=1),
            'p',
            _origin(str(uuid4())),
        )
    turns.handle.assert_not_awaited()


async def test_an_origin_without_an_account_keeps_its_values_as_shared() -> None:
    turns = MagicMock()
    turns.handle = AsyncMock()
    runner = ScheduledTurnRunner(MagicMock(), lambda: turns, runs=MagicMock)
    await runner.answer(RunClaim(run=UUID(int=1), number=1), 'p', _origin(None))

    prompt = turns.handle.call_args.args[0].prompts[0]
    assert (prompt.memory_scope, prompt.exclusive_bindings) == ('old', ())


def _callback(account: UUID) -> ClaimedDelivery:
    return ClaimedDelivery(
        claim=RunClaim(run=uuid4(), number=2),
        trigger_name='callback',
        delivery=uuid4(),
        agent='scout',
        channel='tg',
        chat='42',
        session_mode='shared',
        prompt='p',
        answer=None,
        account=account,
    )


@pytest.mark.parametrize('identities', [None, Identities()])
async def test_a_callback_of_an_unreadable_account_fails(
    identities: Identities | None,
) -> None:
    worker = TriggerTurns(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        identities=lambda: identities,
    )
    with pytest.raises(IdentityUnavailableError):
        await worker._resolve_prompt(_callback(uuid4()))


@pytest.mark.parametrize('name', ['webhook:fixture', 'callback:fixture'])
async def test_named_trigger_prefix_does_not_change_its_identity(name: str) -> None:
    from dataclasses import replace

    config = MagicMock()
    config.section.return_value.root = {name: MagicMock(as_handle='alice')}
    identities = AsyncMock()
    identities.find_by_handle.return_value = _user('named')
    turns = TriggerTurns(
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        config=lambda: config,
        identities=lambda: identities,
    )
    claimed = replace(_callback(uuid4()), trigger_name=name, account=None)
    prompt = await turns._resolve_prompt(claimed)
    assert prompt.memory_scope == 'named'
    anonymous = await turns._resolve_prompt(replace(claimed, named=False))
    assert anonymous.memory_scope is None
    identities.find_by_handle.assert_awaited_once_with('alice')
