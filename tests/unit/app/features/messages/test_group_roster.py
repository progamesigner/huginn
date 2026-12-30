import pytest
from pydantic import ValidationError

from app.contracts.auth import ApiClient
from app.features.agents.config import AGENTS
from app.features.messages.conversation_schemas import CreateConversationRequest
from app.features.messages.event_schemas import CreateEvent
from app.features.messages.events import EventHTTP
from app.features.messages.exceptions import ForbiddenAgentError
from tests.helpers.http_api import api_key, make_config


def test_only_groups_accept_distinct_nonempty_rosters() -> None:
    assert CreateConversationRequest(group=True, agents=['scout']).agents == ['scout']
    for data in (
        {'agents': ['scout']},
        {'group': True, 'agents': []},
        {'group': True, 'agents': [' ']},
        {'group': True, 'agents': ['scout', 'scout']},
    ):
        with pytest.raises(ValidationError):
            CreateConversationRequest.model_validate(data)


@pytest.mark.parametrize(
    'options',
    [
        {},
        {'agent': 'outside'},
        {'agent': 'outside', 'reply_all': True},
        {'agent': 'outside', 'discuss': True},
        {'agent': 'scout', 'discuss': True, 'participants': ['scout', 'outside']},
    ],
)
def test_group_cannot_select_an_agent_outside_the_roster(
    options: dict[str, object],
) -> None:
    service = object.__new__(EventHTTP)
    service.config = make_config(api_key())
    agents = service.config.section(AGENTS).root
    agents['outside'] = agents['scout']
    client = ApiClient('web', frozenset(agents), 'outside')
    body = CreateEvent.model_validate(
        {
            'target': {'channel': 'http-group', 'chat': 'group'},
            'text': 'Plan',
            'respond': True,
            **options,
        },
    )
    assert 'outside' in service._group_reply(body, client, None)
    with pytest.raises(ForbiddenAgentError):
        service._group_reply(body, client, ['scout', 'concierge'])


def test_reply_all_intersects_the_current_key_with_the_roster() -> None:
    service = object.__new__(EventHTTP)
    service.config = make_config(api_key())
    client = ApiClient('web', frozenset({'scout', 'concierge'}))
    body = CreateEvent.model_validate(
        {
            'target': {'channel': 'http-group', 'chat': 'group'},
            'text': 'Plan',
            'respond': True,
            'reply_all': True,
        },
    )
    for roster in (None, ['scout', 'removed', 'concierge']):
        assert service._group_reply(body, client, roster) == ('concierge', 'scout')
    with pytest.raises(ForbiddenAgentError):
        service._group_reply(body, client, ['scout'])


def test_runner_discussion_requires_explicit_executor_permission() -> None:
    from dataclasses import replace

    from app.features.agents.config import GroupCapabilities

    service = object.__new__(EventHTTP)
    service.config = make_config(api_key())
    agents = service.config.section(AGENTS).root
    runner = 'shared/test/public'
    agents['scout'] = agents['scout'].model_copy(
        update={
            'group': GroupCapabilities.model_validate({'runner': {'executor': runner}}),
        },
    )
    client = ApiClient(
        'web',
        frozenset({'scout', 'concierge'}),
        run_executors=frozenset(),
    )
    body = CreateEvent.model_validate(
        {
            'target': {'channel': 'http-group', 'chat': 'group'},
            'text': 'Plan',
            'respond': True,
            'reply_all': True,
        },
    )
    with pytest.raises(ForbiddenAgentError):
        service._group_reply(body, client, None)
    approved = replace(client, run_executors=frozenset({runner}))
    names = service._group_reply(body, approved, None)
    assert names == ('concierge', 'scout')
    old = service._discussion_runners(names)
    assert old['scout'].executor == runner
    agents['scout'] = agents['scout'].model_copy(update={'group': GroupCapabilities()})
    assert service._discussion_runners(names) != old
