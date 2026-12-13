import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import JsonValue, ValidationError

from app.contracts.channels import MessageDeliveryUncertainError, MessageOptions
from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.exts.telegram.rendering import render_message
from app.features.agents.config import AgentConfig, AgentConfigList, ToolRef
from app.features.agents.entities import TurnScope
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import ActionProposal, Choice, Interaction
from app.features.mcp.worker import LENT, WorkerTools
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
    )
    result = await AskUserTool(service, turn).invoke('{"question":"Continue?"}')
    assert isinstance(result, str)
    assert 'Do not repeat' in json.loads(result)['instruction']
    spec = service.create.call_args.args[2]
    assert spec.account == account
    assert spec.agent_run_id == run
    assert {'present_options', 'ask_user'} <= LENT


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
    origin = RunOrigin(
        run_id=run,
        actor='person',
        agent='scout',
        channel='primary',
        chat='42',
        account=str(account),
    )
    foreground = TurnScope(
        run_id=run,
        actor=origin.actor,
        agent=origin.agent,
        channel=origin.channel,
        chat=origin.chat,
        account=origin.account,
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
        worker = WorkerTools(lambda: (source,), lambda: config)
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
            'instruction': 'Do not execute the proposed action.',
        }

    channel, chat, spec = service.create.call_args.args
    delivery = service.create.call_args.kwargs['delivery']
    assert (channel, chat) == (origin.channel, origin.chat)
    assert spec == ActionProposal(
        account=account,
        agent_run_id=run,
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
    service = AsyncMock(spec=InteractionServiceContract)
    scope = TurnScope(
        worker=True,
        run_id=uuid4(),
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
    assert result == 'Action proposals require a worker run with a linked account.'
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
    from unittest.mock import MagicMock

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
    service.cancel.assert_awaited_once_with('primary', '42')
