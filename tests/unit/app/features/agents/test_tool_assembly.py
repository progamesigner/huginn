from pathlib import Path
from typing import Annotated, override

import pytest
from pydantic import Field

from app.features.agents.config import AgentConfig, SkillsConfig, load_instructions
from app.features.agents.contracts import (
    NamedTool,
    ToolHarvest,
    ToolOutput,
    ToolParams,
    ToolSource,
    TypedTool,
)
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import AgentError, DuplicateToolNameError
from app.features.agents.services import build_tool_set
from app.features.permissions.entities import (
    Absent,
    LastValid,
    Policy,
    PolicyInput,
    Rule,
    Unavailable,
    Valid,
)
from app.features.permissions.services import (
    PermissionGate,
    PolicyDocuments,
    ServerInfo,
    no_documents,
)
from lib.llm import ToolCallSegment
from tests.helpers.logging import make_logger

_SCOPE = TurnScope(actor='user:1', agent='test', channel='test', chat='1')


class EchoParams(ToolParams):
    text: Annotated[str, Field()]


class EchoTool(TypedTool[EchoParams]):
    name = 'echo'
    description = 'Echo the text back'
    params = EchoParams

    @override
    async def run(self, params: EchoParams) -> ToolOutput:
        return params.text


class FakeSource(ToolSource):
    named: tuple[NamedTool, ...]
    seen: list[AgentConfig]
    unreachable: tuple[str, ...]

    def __init__(self, *names: str, unreachable: tuple[str, ...] = ()) -> None:
        self.named = tuple((name, EchoTool()) for name in names)
        self.seen = []
        self.unreachable = unreachable

    @override
    async def collect(self, agent: AgentConfig, scope: TurnScope) -> ToolHarvest:
        self.seen.append(agent)
        return ToolHarvest(tools=self.named, unreachable=self.unreachable)


def _agent(*, skills: SkillsConfig | None = None) -> AgentConfig:
    return AgentConfig(
        description='x',
        instructions='y',
        skills=skills or SkillsConfig(),
    )


async def test_build_tool_set_merges_every_source() -> None:
    tools, unreachable = await build_tool_set(
        (FakeSource('echo'), FakeSource('recall', 'skill')),
        _agent(),
        _SCOPE,
        logger=make_logger(),
    )

    assert set(tools.tools) == {'echo', 'recall', 'skill'}
    assert unreachable == ()


async def test_build_tool_set_gathers_what_every_source_could_not_reach() -> None:
    _, unreachable = await build_tool_set(
        (
            FakeSource('echo', unreachable=('muninn',)),
            FakeSource('recall', unreachable=('skills',)),
        ),
        _agent(),
        _SCOPE,
        logger=make_logger(),
    )

    assert unreachable == ('muninn', 'skills')


async def test_build_tool_set_drops_a_denied_tool() -> None:
    # NOTE: the denial narrows what the agent is configured with -- a caller may take
    # tools away from a turn, never add one the agent does not already have
    tools, _ = await build_tool_set(
        (FakeSource('echo', 'recall'),),
        _agent(),
        _SCOPE,
        frozenset({'recall'}),
        logger=make_logger(),
    )

    assert set(tools.tools) == {'echo'}


async def test_build_tool_set_denying_an_absent_tool_adds_nothing() -> None:
    tools, _ = await build_tool_set(
        (FakeSource('echo'),),
        _agent(),
        _SCOPE,
        frozenset({'recall'}),
        logger=make_logger(),
    )

    assert set(tools.tools) == {'echo'}


async def test_build_tool_set_is_empty_without_sources() -> None:
    tools, _ = await build_tool_set((), _agent(), _SCOPE, logger=make_logger())

    assert tools.tools == {}


async def test_build_tool_set_hands_every_source_the_agent() -> None:
    agent = _agent()
    sources = (FakeSource('echo'), FakeSource('recall'))

    await build_tool_set(sources, agent, _SCOPE, logger=make_logger())

    assert [source.seen for source in sources] == [[agent], [agent]]


async def test_build_tool_set_rejects_a_name_claimed_by_two_sources() -> None:
    with pytest.raises(DuplicateToolNameError, match='echo'):
        await build_tool_set(
            (FakeSource('echo'), FakeSource('echo')),
            _agent(),
            _SCOPE,
            logger=make_logger(),
        )


def test_load_instructions_returns_inline_instructions() -> None:
    agent = AgentConfig(description='x', instructions='be helpful')

    assert load_instructions(agent) == 'be helpful'


def test_load_instructions_reads_instructions_file(tmp_path: Path) -> None:
    path = tmp_path / 'scout.txt'
    path.write_text('mounted instructions', encoding='utf-8')
    agent = AgentConfig(description='x', instructions_file=str(path))

    assert load_instructions(agent) == 'mounted instructions'


def test_load_instructions_raises_when_neither_is_set() -> None:
    agent = AgentConfig(description='x')

    with pytest.raises(AgentError):
        load_instructions(agent)


class RecallTool(EchoTool):
    name = 'recall'


class TwoTools(FakeSource):
    def __init__(self) -> None:
        super().__init__()
        self.named = (('echo', EchoTool()), ('recall', RecallTool()))


def _gate(
    policy: Policy,
    documents: PolicyDocuments = no_documents,
) -> PermissionGate:
    return PermissionGate(
        lambda: policy,
        lambda: None,
        lambda: None,
        lambda _: ServerInfo(),
        logger=make_logger(),
        documents=documents,
    )


async def test_a_gate_without_rules_offers_and_runs_every_tool() -> None:
    tools, _ = await build_tool_set(
        (FakeSource('echo'),),
        _agent(),
        _SCOPE,
        logger=make_logger(),
        gate=_gate(Policy()),
    )

    assert set(tools.tools) == {'echo'}
    result, _ = await tools.execute(
        ToolCallSegment(id='1', name='echo', arguments='{"text": "hi"}'),
    )
    assert (result.content, result.error) == ('hi', False)


async def test_a_denied_tool_is_not_offered_and_says_so_when_called() -> None:
    tools, _ = await build_tool_set(
        (FakeSource('echo'),),
        _agent(),
        _SCOPE,
        logger=make_logger(),
        gate=_gate(Policy(ceiling=(Rule(tool='echo', action='deny'),))),
    )

    assert not tools.tools
    result, _ = await tools.execute(
        ToolCallSegment(id='1', name='echo', arguments='{"text": "hi"}'),
    )
    assert result.error
    assert 'denied by the permission policy' in result.content


@pytest.mark.parametrize(
    ('documents', 'offered'),
    [
        ((Absent(),), {'echo', 'recall'}),
        ((Unavailable(),), {'recall'}),
        ((TimeoutError(),), {'recall'}),
        ((ValueError('bad YAML'),), {'recall'}),
        ((LastValid(rules=(Rule(tool='echo', action='deny'),)),), {'recall'}),
        (
            (
                Valid(rules=(Rule(tool='echo', action='deny'),)),
                Valid(rules=(Rule(tool='recall', action='deny'),)),
            ),
            set[str](),
        ),
    ],
    ids=['absent', 'unavailable', 'timeout', 'bad-document', 'last-valid', 'mixed'],
)
async def test_unreadable_permissions_fail_closed(
    documents: tuple[PolicyInput | Exception, ...],
    offered: set[str],
) -> None:
    async def read(_scope: TurnScope) -> tuple[PolicyInput, ...]:
        for document in documents:
            if isinstance(document, Exception):
                raise document
        return tuple(d for d in documents if not isinstance(d, Exception))

    tools, _ = await build_tool_set(
        (TwoTools(),),
        _agent(),
        _SCOPE,
        logger=make_logger(),
        gate=_gate(Policy(safe=('recall',)), read),
    )

    assert set(tools.tools) == offered
