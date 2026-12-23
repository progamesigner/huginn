"""Workflow steps under the permission gate, which wraps every tool of the turn."""

import json
from typing import cast, override
from uuid import UUID, uuid4

from pydantic import JsonValue

from app.features.agents.contracts import ToolOutput
from app.features.agents.entities import TurnPrompt, TurnRequest
from app.features.interactions.approvals import payload_digest
from app.features.interactions.contracts import (
    ApprovalServiceContract,
    InteractionServiceContract,
)
from app.features.interactions.entities import ActionProposal
from app.features.permissions.entities import Action, Policy, Rule
from app.features.permissions.services import PermissionGate, ServerInfo
from lib.llm import ToolCallChunk
from tests.helpers.logging import make_logger
from tests.unit.app.features.agents.test_agent_runner import EchoParams, EchoTool
from tests.unit.app.features.agents.test_turn_handler import FakeSource

from .test_workflows import WRITTEN, Setup, request

ACCOUNT = str(uuid4())
MAIL = """---
description: Send two mails
steps:
- {id: first, agent: writer, task: Mail Ann, tools: [mail]}
- {id: second, agent: writer, task: Mail Bob, tools: [mail], needs: [first]}
---
"""


class Mail(EchoTool):
    def __init__(self) -> None:
        self.sent = list[str]()

    @override
    async def run(self, params: EchoParams) -> ToolOutput:
        self.sent.append(params.text)
        return 'sent'


class People(ApprovalServiceContract):
    """Cards shown to a person, and the single-use approvals they gave."""

    def __init__(self) -> None:
        self.cards = list[ActionProposal]()
        self.approved = list[bytes]()

    async def create(
        self,
        channel: str,
        chat: str,
        spec: ActionProposal,
        *,
        thread_key: str = '',
    ) -> tuple[object, bool]:
        self.cards.append(spec)
        return object(), True

    def approve(self) -> None:
        self.approved.append(payload_digest(self.cards[-1].payload))

    @override
    async def claim(self, account: UUID, payload: dict[str, JsonValue]) -> bool:
        if (digest := payload_digest(payload)) not in self.approved:
            return False
        self.approved.remove(digest)
        return True

    @override
    async def waiting(self, account: UUID, payload: dict[str, JsonValue]) -> bool:
        return False

    @override
    async def opened(self, run: UUID) -> bool:
        return False

    @override
    async def discard(self, account: UUID, payload: dict[str, JsonValue]) -> None:
        pass

    def gate(self, action: Action) -> PermissionGate:
        return PermissionGate(
            lambda: Policy(ceiling=(Rule(tool='mail', action=action),)),
            lambda: cast(InteractionServiceContract, self),
            lambda: self,
            lambda _: ServerInfo(),
            logger=make_logger(),
        )


def mail(to: str) -> tuple[ToolCallChunk, ...]:
    return (
        ToolCallChunk(
            index=0,
            id=to,
            name='mail',
            arguments=json.dumps({'text': to}),
        ),
    )


def attended() -> TurnRequest:
    prompt = TurnPrompt(text='/digest', actor='alice', account=ACCOUNT)
    return request('/digest', prompts=(prompt,))


async def test_a_workflow_runs_when_the_gate_wraps_its_tools() -> None:
    setup = Setup(gate=People().gate('allow'))
    await setup.handler.handle(request('/digest cats'), setup.reply)
    assert setup.reply.fragments == [WRITTEN]


async def test_a_denied_tool_refuses_the_workflow() -> None:
    tool = Mail()
    setup = Setup(
        {'flows/digest.md': MAIL},
        tools=(FakeSource('mail', tool=tool),),
        gate=People().gate('deny'),
    )
    await setup.handler.handle(attended(), setup.reply)
    assert setup.told() == ['command.workflow_refused']
    assert not tool.sent


async def test_each_ask_call_needs_its_own_approval() -> None:
    tool, people = Mail(), People()
    for sent, cards, asked in (([], 1, 'Ann'), (['Ann'], 2, 'Bob')):
        setup = Setup(
            {'flows/digest.md': MAIL},
            tools=(FakeSource('mail', tool=tool),),
            gate=people.gate('ask'),
        )
        setup.llm.calls = [mail('Ann'), (), mail('Bob')]
        await setup.handler.handle(attended(), setup.reply)
        assert tool.sent == sent
        assert len(people.cards) == cards
        assert asked in people.cards[-1].prompt
        assert 'command.workflow_step_failed' in setup.told()
        people.approve()


async def test_unattended_workflow_denies_ask() -> None:
    tool, people = Mail(), People()
    setup = Setup(
        {'flows/digest.md': MAIL},
        tools=(FakeSource('mail', tool=tool),),
        gate=people.gate('ask'),
    )
    setup.llm.calls = [mail('Ann')]
    await setup.handler.handle(request('/digest'), setup.reply)
    assert not people.cards
    assert not tool.sent
    assert len(setup.llm.requests) == 1
    assert setup.told()[1:] == [
        'command.workflow_step_failed',
        'command.workflow_incomplete',
    ]
