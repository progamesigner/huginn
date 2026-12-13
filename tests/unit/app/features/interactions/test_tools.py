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
