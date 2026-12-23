from collections.abc import Sequence
from fnmatch import fnmatchcase
from typing import Literal

from pydantic import Field, JsonValue

from app.core.schema import AppValue
from app.features.agents.contracts import ToolIdentity
from app.features.agents.entities import TurnScope

type Action = Literal['allow', 'ask', 'deny']
# NOTE: the tool that edits these documents, and so the way out of a broken one
CONFIG_TOOL = 'config_documents'

type ConfigKind = Literal['permissions', 'hooks', 'mcp']

_STRICTNESS = {'allow': 0, 'ask': 1, 'deny': 2}


class Rule(AppValue):
    tool: str
    action: Action

    def matches(self, identity: ToolIdentity) -> bool:
        return matches(self.tool, identity)


def matches(pattern: str, identity: ToolIdentity) -> bool:
    """Whether a rule's pattern covers a tool; server and tool never compare joined."""
    if pattern == '*':
        return True
    if not pattern.startswith('mcp__'):
        return identity.server is None and _glob(pattern, identity.tool)
    if identity.server is None:
        return False
    server, separator, tool = pattern.removeprefix('mcp__').partition('__')
    return _glob(server, identity.server) and _glob(
        tool if separator else '*',
        identity.tool,
    )


def _glob(pattern: str, value: str) -> bool:
    # NOTE: `*` is the only wildcard; the other fnmatch syntax is read literally
    escaped = pattern.replace('[', '[[]').replace('?', '[?]')
    return fnmatchcase(value, escaped)


# NOTE: the four states of a policy document; an absent one adds nothing to huginn.yaml
class DocumentKey(AppValue):
    source: str
    kind: ConfigKind
    path: str
    scope: str


class StoredDocument(AppValue):
    # NOTE: None records a removal that was accepted
    value: JsonValue | None
    version: str | None
    revision: int


class PersonalDocument(AppValue):
    """One person's document as it applies now."""

    key: DocumentKey
    turn: TurnScope
    # NOTE: `kept` applies the last valid copy in place of the current file
    state: Literal['absent', 'valid', 'kept', 'unavailable']
    value: dict[str, JsonValue] = Field(default_factory=dict)
    # NOTE: of the file itself; None while there is no file or it cannot be read
    version: str | None = None
    problem: Literal['missing', 'invalid', 'unreadable', 'shared'] | None = None
    revision: int = 0


class Absent(AppValue):
    pass


class Valid(AppValue):
    rules: tuple[Rule, ...]


class LastValid(AppValue):
    rules: tuple[Rule, ...]
    note: str = ''


class Unavailable(AppValue):
    note: str = ''


type PolicyInput = Absent | Valid | LastValid | Unavailable


class Policy(AppValue):
    ceiling: tuple[Rule, ...] = ()
    safe: tuple[str, ...] = ()
    documents: tuple[PolicyInput, ...] = ()

    def asks(self) -> bool:
        """Whether any rule, of huginn.yaml or a document, can ask for approval."""
        rules = list(self.ceiling)
        for document in self.documents:
            if isinstance(document, (Valid, LastValid)):
                rules.extend(document.rules)
        return any(rule.action == 'ask' for rule in rules)

    def decide(self, *identities: ToolIdentity) -> Action:
        """The strictest answer of huginn.yaml and every document; aliases share one."""
        answers = [_first(self.ceiling, identities)]
        for document in self.documents:
            match document:
                case LastValid() | Unavailable() if ToolIdentity(None, CONFIG_TOOL) in (
                    identities
                ):
                    pass
                case Valid(rules=rules) | LastValid(rules=rules):
                    answers.append(_first(rules, identities))
                case Unavailable():
                    safe = any(matches(p, i) for p in self.safe for i in identities)
                    answers.append('allow' if safe else 'deny')
                case Absent():
                    pass
        return max(answers, key=_STRICTNESS.__getitem__)

    def notes(self) -> tuple[str, ...]:
        return tuple(
            document.note
            for document in self.documents
            if isinstance(document, LastValid | Unavailable) and document.note
        )


def _first(rules: Sequence[Rule], identities: Sequence[ToolIdentity]) -> Action:
    for rule in rules:
        if any(rule.matches(identity) for identity in identities):
            return rule.action
    return 'allow'


def merge(ceiling: Policy, *documents: PolicyInput) -> Policy:
    """Add documents under huginn.yaml; they can only tighten what it allows.

    A turn that mixes accounts passes every account's document.
    """
    return Policy(
        ceiling=ceiling.ceiling,
        safe=ceiling.safe,
        documents=(*ceiling.documents, *documents),
    )


def strictness(action: Action) -> int:
    return _STRICTNESS[action]
