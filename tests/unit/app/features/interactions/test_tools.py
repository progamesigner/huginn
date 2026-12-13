import json
from unittest.mock import AsyncMock
from uuid import uuid4

from app.features.agents.entities import TurnScope
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Choice, Interaction
from app.features.mcp.worker import LENT
from app.features.tools.interactions.tool import AskUserTool, PresentOptionsTool
from tests.helpers.clock import FakeClock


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
    from app.contracts.runs import RunOrigin
    from app.core.config.registry import HuginnConfig
    from app.features.agents.config import AgentConfig, AgentConfigList
    from app.features.agents.contracts import ToolHarvest, ToolSource
    from app.features.mcp.worker import WorkerTools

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
