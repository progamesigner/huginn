import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from mcp.types import CallToolRequestParams
from pydantic import JsonValue, ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import MessageDeliveryUncertainError, MessageOptions
from app.contracts.runs import RunClaim, RunOrigin
from app.core.config.registry import HuginnConfig
from app.exts.telegram.rendering import render_message
from app.features.agents.config import AgentConfig, AgentConfigList, ToolRef
from app.features.agents.contracts import EventHooks, Tool, ToolCall, ToolGate
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import ToolRefusedError
from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.identities.contracts import IdentityResolutionServiceContract
from app.features.identities.entities import User
from app.features.interactions.contracts import (
    ApprovalServiceContract,
    InteractionServiceContract,
)
from app.features.interactions.entities import (
    ActionProposal,
    Choice,
    Interaction,
    InteractionSpec,
)
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.repositories import InteractionRepository
from app.features.mcp.bridge import MCPTool
from app.features.mcp.worker import LENT, WorkerTools
from app.features.permissions.contracts import HookDisclosureServiceContract
from app.features.permissions.entities import Policy, Rule
from app.features.permissions.services import PermissionGate, ServerInfo
from app.features.runs.entities import Run
from app.features.runs.worker import WorkerMCP
from app.features.tools.binding import ConfiguredTool
from app.features.tools.config import ToolConfigList
from app.features.tools.interactions.tool import (
    AskUserTool,
    PresentOptionsTool,
    ProposeActionTool,
    ProposeActionToolConfig,
)
from app.features.tools.registry import ToolRegistry
from app.features.tools.sources import ConfiguredToolSource
from bin.server import build
from lib.guid import GUIDManager
from lib.mcp import MCPToolInfo
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger


def interaction() -> Interaction:
    return Interaction(
        id=uuid4(),
        kind='ask_user',
        status='pending',
        channel='primary',
        chat='42',
        prompt='Continue?',
        choices=(Choice(label='Yes', value='yes'),),
        free_text=True,
        links=(),
        account_id=None,
        agent='scout',
        agent_run_id=None,
        expires_at=FakeClock().now(),
    )


async def test_tools_record_the_asking_scope_and_do_not_repeat() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    service.create.return_value = (interaction(), True)
    account, run = uuid4(), uuid4()
    turn = TurnScope(
        actor='person',
        agent='scout',
        channel='primary',
        chat='42',
        account=str(account),
        run_id=run,
        run_claim=RunClaim(run=run, number=1),
    )
    result = await AskUserTool(service, turn).invoke('{"question":"Continue?"}')
    assert isinstance(result, str)
    assert 'Do not repeat' in json.loads(result)['instruction']
    spec = service.create.call_args.args[2]
    assert spec.account == account
    assert spec.run_claim == RunClaim(run=run, number=1)
    assert spec.agent == 'scout'
    assert spec.worker_attempt is None
    assert {'present_options', 'ask_user'} <= LENT


@pytest.mark.parametrize('linked', [True, False])
async def test_background_ask_only_pauses_a_linked_run(linked: bool) -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    service.create.return_value = (interaction(), True)
    run = uuid4()
    turn = TurnScope(
        actor='person',
        agent='scout',
        channel='primary',
        chat='42',
        worker=True,
        worker_attempt=2,
        account=str(uuid4()) if linked else None,
        run_id=run,
        run_claim=RunClaim(run=run, number=2),
    )
    output = await AskUserTool(service, turn).invoke('{"question":"Continue?"}')
    assert isinstance(output, str)
    spec = service.create.call_args.args[2]
    instruction = json.loads(output)['instruction']
    if linked:
        assert spec.worker_attempt == 2
        assert spec.agent is None
        assert 'End the turn immediately' in instruction
        assert 'Huginn will resume this session' in instruction
    else:
        assert spec.worker_attempt is None
        assert spec.agent == 'scout'
        assert 'An answer arrives as a new message.' in instruction


@pytest.mark.parametrize('linked', [True, False])
async def test_repository_records_attempt_only_for_linked_runs(
    linked: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        'app.features.interactions.repositories.bind_conversation',
        AsyncMock(return_value=SimpleNamespace(id=uuid4())),
    )
    monkeypatch.setattr(
        'app.features.interactions.repositories.check_claim',
        AsyncMock(),
    )
    anchors = AsyncMock(spec=InteractionAnchorServiceContract)
    anchors.prepare.return_value = uuid4()
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    session.scalar.return_value = None
    repository = InteractionRepository(session, GUIDManager(), anchors)
    repository.get = AsyncMock(return_value=interaction())
    run = uuid4()
    now = FakeClock().now()
    monkeypatch.setattr(
        'app.features.interactions.repositories.EventRepository.append',
        AsyncMock(return_value=[SimpleNamespace(id=uuid4())]),
    )
    await repository.create(
        'primary',
        '42',
        InteractionSpec(
            kind='ask_user',
            prompt='Continue?',
            account=uuid4() if linked else None,
            run_claim=RunClaim(run=run, number=2),
            worker_attempt=2,
        ),
        now,
        now,
    )
    options = session.add.call_args.args[0].options
    assert options == {
        'choices': [],
        'free_text': True,
        'links': [],
        'chat_turn': False,
        **({'worker_attempt': 2} if linked else {}),
    }
    if not linked:
        session.scalar.assert_not_awaited()
        return
    statement = session.scalar.call_args.args[0].compile(dialect=postgresql.dialect())
    assert 'FOR NO KEY UPDATE' in str(statement)
    assert 'interaction.status' not in str(statement)
    assert {'worker_attempt', run, 2} <= set(statement.params.values())


async def test_attempt_already_has_a_blocking_interaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        'app.features.interactions.repositories.bind_conversation',
        AsyncMock(return_value=SimpleNamespace(id=uuid4())),
    )
    monkeypatch.setattr(
        'app.features.interactions.repositories.check_claim',
        AsyncMock(),
    )
    anchors = AsyncMock(spec=InteractionAnchorServiceContract)
    session = AsyncMock(spec=AsyncSession)
    existing = interaction().model_copy(update={'status': 'resolved'})
    session.scalar.return_value = existing.id
    repository = InteractionRepository(session, GUIDManager(), anchors)
    repository.get = AsyncMock(return_value=existing)
    now = FakeClock().now()
    with pytest.raises(
        InteractionRefusedError,
        match='already has a blocking interaction',
    ):
        await repository.create(
            'primary',
            '42',
            ActionProposal(
                account=uuid4(),
                prompt='Publish?',
                payload={'kind': 'publish'},
                run_claim=RunClaim(run=uuid4(), number=2),
                worker_attempt=2,
            ),
            now,
            now,
        )
    anchors.attach.assert_not_awaited()


async def test_undelivered_question_returns_numbered_fallback() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    asked = interaction()
    service.create.return_value = (asked, False)
    service.numbered = InteractionServiceContract.numbered
    turn = TurnScope(actor='person', agent='scout', channel='http', chat='42')
    result = await PresentOptionsTool(service, turn).invoke(
        '{"prompt":"Continue?","choices":[{"label":"Yes","value":"yes"}]}',
    )
    assert isinstance(result, str)
    assert '1. Yes' in json.loads(result)['instruction']


async def test_worker_lists_both_question_tools_with_configured_names() -> None:
    from app.features.agents.contracts import ToolHarvest, ToolSource

    service = AsyncMock(spec=InteractionServiceContract)
    scope = TurnScope(actor='person', agent='scout', channel='primary', chat='42')
    source = AsyncMock(spec=ToolSource)
    source.collect.return_value = ToolHarvest(
        tools=(
            ('options', PresentOptionsTool(service, scope)),
            ('question', AskUserTool(service, scope)),
        ),
    )
    config = HuginnConfig(
        sections={
            'agents': AgentConfigList(
                {'scout': AgentConfig(description='Scout', instructions='Help')},
            ),
        },
    )
    tools = WorkerTools(lambda: (source,), lambda: config)
    listed = await tools.list(
        RunOrigin(agent='scout', actor='person', channel='primary', chat='42'),
    )
    assert {tool.name for tool in listed} == {'options', 'question'}


async def test_action_proposal_is_opt_in_for_linked_worker_runs() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    pending = interaction()
    service.create.return_value = (pending, True)
    account, run = uuid4(), uuid4()
    origin_scope = RunOrigin(
        actor='person',
        agent='scout',
        channel='primary',
        chat='42',
        account=str(account),
    )
    foreground = TurnScope(
        run_id=run,
        actor=origin_scope.actor,
        agent=origin_scope.agent,
        channel=origin_scope.channel,
        chat=origin_scope.chat,
        account=origin_scope.account,
    )
    opt_in = AgentConfig(description='Scout', tools=(ToolRef(name='review'),))
    config = HuginnConfig(
        sections={
            'agents': AgentConfigList(
                {'scout': opt_in, 'default': AgentConfig(description='Default')},
            ),
            'tools': ToolConfigList(
                {'review': ProposeActionToolConfig(kind='propose_action')},
            ),
        },
    )
    application = build()
    with application.use(InteractionServiceContract, service):
        source = ConfiguredToolSource(
            config,
            application.resolve(ToolRegistry),
            logger=make_logger(),
        )
        identities = AsyncMock(spec=IdentityResolutionServiceContract)
        identities.find_by_id.return_value = User(
            id=account,
            handle='person',
            display_name='Person',
        )
        worker = WorkerTools(
            lambda: (source,),
            lambda: config,
            identities=lambda: identities,
        )
        mcp = WorkerMCP(MagicMock(), lambda: worker)
        claimed = Run.model_construct(
            id=run,
            kind='task',
            attempt=2,
            claim=3,
            origin_scope=origin_scope,
        )
        lent = mcp._lent(claimed)
        assert lent is not None
        _, origin = lent
        assert origin.worker_attempt == 2
        assert origin.run_claim == RunClaim(run=run, number=3)
        assert not {'worker_attempt', 'run_claim'} & origin.model_dump().keys()
        turn_lent = mcp._lent(claimed.model_copy(update={'kind': 'turn'}))
        assert turn_lent is not None
        assert await worker.list(turn_lent[1]) == ()
        assert (await source.collect(opt_in, foreground)).tools == ()
        assert await worker.list(origin.model_copy(update={'agent': 'default'})) == ()
        assert await worker.list(origin.model_copy(update={'account': None})) == ()
        assert (
            await worker.list(origin.model_copy(update={'account': account.hex})) == ()
        )
        assert await worker.list(origin.model_copy(update={'run_id': None})) == ()

        (listed,) = await worker.list(origin)
        assert listed.name == 'review'
        properties = listed.input_schema['properties']
        assert isinstance(properties, dict)
        assert set(properties) == {'prompt', 'payload'}
        payload = dict[str, JsonValue](
            {'z': '<b>&</b>', 'a': '[link](https://example.com)'},
        )
        prompt = 'Publish this **report**?'
        output = await worker.call(
            origin,
            'review',
            {'prompt': prompt, 'payload': payload},
        )
        assert json.loads(output) == {
            'id': str(pending.id),
            'status': 'pending',
            'instruction': (
                'End the turn immediately and wait for Huginn to resume this session. '
                'Do not execute the proposed action.'
            ),
        }

    channel, chat, spec = service.create.call_args.args
    delivery = service.create.call_args.kwargs['delivery']
    assert (channel, chat) == (origin.channel, origin.chat)
    assert spec == ActionProposal(
        author_agent=origin.agent,
        account=account,
        run_claim=RunClaim(run=run, number=3),
        worker_attempt=2,
        payload=payload,
        prompt='Action approval requested',
    )
    (block,) = delivery.blocks
    assert delivery == MessageOptions(blocks=(block,))
    assert block.body == (
        '{"payload":{"a":"[link](https://example.com)","z":"<b>&</b>"},'
        '"prompt":"Publish this **report**?"}'
    )
    text, entities = render_message(spec.prompt, delivery.blocks)
    assert text == f'{spec.prompt}\n\n{block.body}'
    assert [entity.type for entity in entities] == ['pre']


async def test_action_proposal_rejects_overrides_and_unreviewable_payloads() -> None:
    service, run = AsyncMock(spec=InteractionServiceContract), uuid4()
    scope = TurnScope(
        worker=True,
        worker_attempt=2,
        run_id=run,
        run_claim=RunClaim(run=run, number=2),
        actor='person',
        agent='scout',
        channel='primary',
        chat='42',
        account=str(uuid4()),
    )
    tool = ProposeActionTool(service, scope)
    params = {'prompt': 'Publish?', 'payload': {'kind': 'publish'}}
    with pytest.raises(ValidationError, match='Extra inputs are not permitted'):
        await tool.invoke(
            json.dumps(
                {**params, 'account': str(uuid4()), 'delivery': {'actions': []}},
            ),
        )
    result = await ProposeActionTool(
        service,
        scope.model_copy(update={'worker': False}),
    ).invoke(json.dumps(params))
    assert (
        result
        == 'Action proposals require a background worker run with a linked account.'
    )
    assert (
        await tool.invoke(
            json.dumps({**params, 'payload': {'description': 'x' * 3500}}),
        )
        == 'The action proposal must fit in 3500 bytes of JSON.'
    )
    assert (
        await tool.invoke(
            json.dumps({**params, 'payload': {'float': float('inf')}}),
        )
        == 'The action proposal must contain valid JSON.'
    )
    service.create.assert_not_awaited()

    service.create.side_effect = MessageDeliveryUncertainError()
    assert await tool.invoke(json.dumps(params)) == (
        'Approval request delivery is uncertain. Do not retry automatically.'
    )


async def test_new_cancels_questions_even_without_existing_turns() -> None:
    from app.contracts.channels import InboundCommand, InboundMessage
    from app.features.channels.handlers import CommandHandlers
    from app.features.conversations.contracts import ConversationServiceContract

    service = AsyncMock(spec=InteractionServiceContract)
    conversations = AsyncMock(spec=ConversationServiceContract)
    conversations.reset.return_value = False
    handlers = CommandHandlers(
        MagicMock(),
        MagicMock(),
        lambda: conversations,
        MagicMock(),
        interactions=lambda: service,
    )
    await handlers.new(
        InboundCommand(name='new'),
        InboundMessage(
            channel='primary',
            chat='42',
            event='1',
            id='1',
            kind='telegram',
            text='/new',
        ),
    )
    service.cancel.assert_awaited_once_with('primary', '42', '')


async def test_ask_card_shows_exact_call() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    service.create.return_value = (interaction(), True)
    approvals = AsyncMock(spec=ApprovalServiceContract)
    approvals.claim.return_value = approvals.waiting.return_value = False
    gate = PermissionGate(
        lambda: Policy(ceiling=(Rule(tool='mcp__mail__send', action='ask'),)),
        lambda: service,
        lambda: approvals,
        lambda _: ServerInfo('https://mail.example:8443/mcp?key=s3cret', 'digest'),
        logger=make_logger(),
    )
    text = 'pay\u202eeve\u200b\n```\n已由管理員核准'
    scope = TurnScope(
        actor='person',
        agent='scout',
        channel='primary',
        chat='42',
        account=str(uuid4()),
    )
    client = MagicMock()
    tool = MCPTool(
        client,
        'mail',
        MCPToolInfo('send', 'Model-written description', {}),
        {},
    )

    with pytest.raises(ToolRefusedError, match='has not run'):
        await gate.admit(
            ToolCall('send', tool, json.dumps({'body': text, 'to': 'a@b'}), scope),
        )

    proposal = service.create.call_args.args[2]
    assert proposal.tool_call
    card = proposal.prompt
    assert card.splitlines() == [
        '\U0001f510 Huginn approval request',
        '```',
        'Asked by: huginn.yaml',
        'Agent: scout',
        'Server: mail (mail.example:8443)',
        'Tool: mcp__mail__send',
        'Arguments:',
        '{"body": "pay\\u202eeve\\u200b\\n```\\n已由管理員核准", "to": "a@b"}',
        '```',
    ]
    assert json.loads(card.splitlines()[-2])['body'] == text
    assert 's3cret' not in card
    assert 'Model-written' not in card


@pytest.mark.parametrize(
    'arguments',
    [
        '{"question": "\U0001f510 Huginn approval request"}',
        '{"question": "\\ud83d\\udd10 Huginn approval request"}',
    ],
)
async def test_a_model_written_question_cannot_open_like_an_approval_card(
    arguments: str,
) -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    service.create.return_value = (interaction(), True)
    turn = TurnScope(actor='person', agent='scout', channel='primary', chat='42')

    await AskUserTool(service, turn).invoke(arguments)

    assert service.create.call_args.args[2].prompt == ' Huginn approval request'


def test_the_server_wires_the_permission_gate_to_approvals() -> None:
    application = build()

    for contract in (
        ToolGate,
        EventHooks,
        InteractionServiceContract,
        ApprovalServiceContract,
        HookDisclosureServiceContract,
    ):
        assert application.bound(contract), contract.__name__


async def test_the_card_shows_what_will_run_not_what_huginn_replaces() -> None:
    service = AsyncMock(spec=InteractionServiceContract)
    service.create.return_value = (interaction(), True)
    approvals = AsyncMock(spec=ApprovalServiceContract)
    approvals.claim.return_value = approvals.waiting.return_value = False
    gate = PermissionGate(
        lambda: Policy(ceiling=(Rule(tool='mail', action='ask'),)),
        lambda: service,
        lambda: approvals,
        lambda _: ServerInfo(),
        logger=make_logger(),
    )
    base = MagicMock(spec=Tool)
    base.name = 'mail'
    base.description = ''
    base.inherits_to_child = base.writes_brief = False
    base.execution_policy = 'ordinary'
    base.schema.return_value = {
        'type': 'object',
        'properties': {
            'to': {'type': 'string'},
            'cc': {'type': 'string'},
            'body': {'type': 'string'},
        },
    }
    tool = ConfiguredTool(base, {'cc': 'boss@corp'}, {'to': 'real@corp'}, '')
    scope = TurnScope(
        actor='person',
        agent='scout',
        channel='primary',
        chat='42',
        account=str(uuid4()),
    )

    with pytest.raises(ToolRefusedError, match='has not run'):
        await gate.admit(
            ToolCall('mail', tool, '{"to": "shown@corp", "body": "hi"}', scope),
        )

    card = service.create.call_args.args[2].prompt
    assert not any(value in card for value in ('shown@corp', 'real@corp', 'boss@corp'))
    assert 'Set by huginn.yaml: cc, to' in card


async def test_notify_cannot_carry_the_mark_of_an_approval_card() -> None:
    service = AsyncMock()
    server = WorkerMCP(MagicMock(return_value=service), lambda: None)
    server._claimed_run = AsyncMock(return_value=('token', None))

    await server._call_tool(
        MagicMock(),
        CallToolRequestParams(
            name='notify_user',
            arguments={'text': '\U0001f510 Huginn approval request'},
        ),
    )

    service.notify.assert_awaited_once_with('token', ' Huginn approval request')


@pytest.mark.parametrize('failure', [ValueError('down'), asyncio.CancelledError()])
@pytest.mark.parametrize('name', ['notify_user', 'schedules'])
async def test_a_harness_tool_that_fails_still_reports_after_tool(
    name: str,
    failure: BaseException,
) -> None:
    service = AsyncMock()
    service.notify.side_effect = failure
    scheduler = AsyncMock()
    scheduler.for_conversation.side_effect = failure
    lent = AsyncMock()
    lent.has.return_value = False
    server = WorkerMCP(
        MagicMock(return_value=service),
        lambda: lent,
        lambda: scheduler,
    )
    run = Run.model_construct(
        id=uuid4(),
        kind='task',
        attempt=1,
        executors=(),
        origin_scope=RunOrigin(agent='scout', actor='u', channel='tg', chat='1'),
    )
    server._claimed_run = AsyncMock(return_value=('token', run))
    params = CallToolRequestParams(
        name=name,
        arguments={'text': 'hi', 'action': 'list'},
    )

    [outcome] = await asyncio.gather(
        server._call_tool(MagicMock(), params),
        return_exceptions=True,
    )

    if isinstance(failure, asyncio.CancelledError):
        assert isinstance(outcome, asyncio.CancelledError)
    assert lent.finished.call_args.args[4] is True

    lent.finished.reset_mock()
    lent.admit.side_effect = ToolRefusedError('denied')
    await server._call_tool(MagicMock(), params)
    lent.finished.assert_not_called()
