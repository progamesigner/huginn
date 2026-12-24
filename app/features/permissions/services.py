import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import override
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import JsonValue

from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import (
    Tool,
    ToolCall,
    ToolGate,
    ToolIdentity,
    identify,
)
from app.features.agents.entities import TurnScope
from app.features.agents.exceptions import ApprovalRequiredError, ToolRefusedError
from app.features.interactions.contracts import (
    ApprovalServiceContract,
    InteractionServiceContract,
)
from app.features.interactions.entities import ActionProposal
from lib.guid import parse_guid
from lib.observability import Logger

from .card import render, render_lines
from .changes import Classification, ConfigChange, classify, rule_diff
from .config import PERMISSIONS, PermissionsConfig
from .entities import Action, Policy, PolicyInput, Rule, Unavailable, merge

APPROVAL_TTL = 3600

# NOTE: the documents of everyone in the turn; the integration step supplies them
type PolicyDocuments = Callable[[TurnScope], Awaitable[Sequence[PolicyInput]]]


async def no_documents(_scope: TurnScope) -> tuple[PolicyInput, ...]:
    return ()


class ServerInfo:
    """Where a server's calls go, and a digest that changes when its config does."""

    def __init__(self, url: str | None = None, digest: str = '') -> None:
        self.url = url
        self.digest = digest


def policy(config: HuginnConfig) -> Policy:
    section = config.sections.get(PERMISSIONS.key)
    if not isinstance(section, PermissionsConfig):
        return Policy()
    return Policy(
        ceiling=tuple(
            Rule(tool=rule.tool, action=rule.action) for rule in section.rules
        ),
        safe=section.safe,
    )


class PermissionGate(ToolGate):
    def __init__(
        self,
        policy: Callable[[], Policy],
        interactions: Callable[[], InteractionServiceContract | None],
        approvals: Callable[[], ApprovalServiceContract | None],
        servers: Callable[[str], ServerInfo],
        *,
        logger: Logger,
        documents: PolicyDocuments = no_documents,
        disclosure: Callable[[], str | None] = lambda: None,
    ) -> None:
        self.policy = policy
        self.interactions = interactions
        self.approvals = approvals
        self.servers = servers
        self.documents = documents
        self.disclosure = disclosure
        self.logger = logger.bind(component='permissions')

    async def _effective(self, scope: TurnScope) -> Policy:
        # NOTE: gathered so that any failure to read tightens instead of propagating
        [result] = await asyncio.gather(self.documents(scope), return_exceptions=True)
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            # NOTE: the cause stays out of the log; it may quote a private document
            self.logger.warning('Could not read permission documents')
            documents = (Unavailable(),)
        else:
            documents = tuple(result)
        return merge(self.policy(), *documents)

    @override
    async def decide(
        self,
        identities: Sequence[ToolIdentity],
        scope: TurnScope,
    ) -> Action:
        return (await self._effective(scope)).decide(*identities)

    @override
    async def admit(self, call: ToolCall) -> None:
        identities = identify(call.name, call.tool)
        policy = await self._effective(call.scope)
        match policy.decide(*identities):
            case 'allow':
                # NOTE: a person with documents can be asked about an edit of them
                if policy.asks() or policy.documents:
                    await self._hold_back(call)
            case 'deny':
                raise ToolRefusedError(
                    f'tool {call.name!r} is denied by the permission policy'
                    + ''.join(f'; {text}' for text in policy.notes()),
                )
            case 'ask':
                await self._approve(call, identities)

    async def _hold_back(self, call: ToolCall) -> None:
        """Refuse an allowed call while a card of this turn awaits its answer."""
        run, approvals = call.scope.run_id, self.approvals()
        # NOTE: asked of the database, so that every replica sees the same cards
        if run is not None and approvals is not None and await approvals.opened(run):
            # NOTE: this type also fails a workflow step, which could otherwise claim success
            raise ApprovalRequiredError(
                f'tool {call.name!r} has not run: this turn waits for approval. '
                'Answer now without calling tools.',
            )

    async def admit_change(
        self,
        change: ConfigChange,
        current_version: str,
        scope: TurnScope,
    ) -> Classification:
        """Return when the change may be written now, over `old_version` only.

        Raises ToolRefusedError while it needs an approval it does not have. The
        writer must still write with `old_version` as the expected version.
        """
        what = f'the change to {change.document!r}'
        payload = dict[str, JsonValue](
            kind='config_change',
            agent=scope.agent,
            channel=scope.channel,
            chat=scope.chat,
            **({'thread_key': scope.thread_key} if scope.thread_key else {}),
            memory_scope=scope.memory_scope,
            config=change.kind,
            document=change.document,
            old_version=change.old_version,
            old=_digest(change.old),
            new=change.new,
        )
        if current_version != change.old_version:
            await self._discard(scope, payload)
            raise ToolRefusedError(
                f'{what} is stale: the document changed; read it again',
            )
        classification = classify(change.old, change.new, change.kind)
        if classification.verdict == 'needs_approval':
            account, approvals, interactions = self._approver(scope, what)
            fields = [
                ('Asked by', 'Huginn'),
                ('Agent', scope.agent),
                ('Memory scope', scope.memory_scope or 'none'),
                ('Document', f'{change.document} ({change.kind})'),
                ('Replaces version', change.old_version),
            ]
            if change.kind == 'hooks' and (disclosed := self.disclosure()):
                fields.append(('Hooks receive', disclosed))
            # NOTE: rules act in order, so their card shows every one in its place
            permissions = change.kind == 'permissions'
            diff = rule_diff(change.old, change.new) if permissions else None
            card = (
                render_lines(fields, 'Rules', diff)
                if diff is not None
                else render(
                    fields,
                    'Changes',
                    [item.model_dump() for item in classification.changes],
                    ascii_only=permissions,
                )
            )
            await self._request(
                scope,
                what,
                'make exactly the same change again',
                payload,
                card,
                account,
                approvals,
                interactions,
                too_long='; the person can edit the document by hand',
            )
        return classification

    async def _discard(self, scope: TurnScope, payload: dict[str, JsonValue]) -> None:
        account, approvals = parse_guid(scope.account), self.approvals()
        if account is None or approvals is None:
            return
        # NOTE: spends an approval already given, and withdraws a card still waiting
        await approvals.claim(account, payload)
        await approvals.discard(account, payload)

    def _approver(
        self,
        scope: TurnScope,
        what: str,
    ) -> tuple[UUID, ApprovalServiceContract, InteractionServiceContract]:
        account = parse_guid(scope.account)
        approvals, interactions = self.approvals(), self.interactions()
        if account is None or str(account) != scope.account:
            raise ApprovalRequiredError(
                f'{what} needs approval, and this turn has no single linked account '
                'to approve it',
            )
        if approvals is None or interactions is None:
            raise ApprovalRequiredError(
                f'{what} needs approval, which is unavailable here',
            )
        return account, approvals, interactions

    async def _approve(
        self,
        call: ToolCall,
        identities: Sequence[ToolIdentity],
    ) -> None:
        what = f'tool {call.name!r}'
        account, approvals, interactions = self._approver(call.scope, what)
        unbindable = f'{what} needs a JSON object of finite values'
        try:
            arguments = json.loads(call.arguments) if call.arguments.strip() else {}
            json.dumps(arguments, allow_nan=False)
        except ValueError:
            raise ToolRefusedError(unbindable) from None
        if not isinstance(arguments, dict):
            raise ToolRefusedError(unbindable)
        payload = self._payload(call, identities[0], arguments)
        await self._request(
            call.scope,
            what,
            'call it once with exactly the same arguments',
            payload,
            self._card(call, identities[0], arguments),
            account,
            approvals,
            interactions,
        )

    async def _request(
        self,
        scope: TurnScope,
        what: str,
        again: str,
        payload: dict[str, JsonValue],
        card: str | None,
        account: UUID,
        approvals: ApprovalServiceContract,
        interactions: InteractionServiceContract,
        too_long: str = '',
    ) -> None:
        """Return by spending an approval of exactly this payload, or ask and raise."""
        try:
            if await approvals.claim(account, payload):
                return
            waiting = await approvals.waiting(account, payload)
        except ValueError:
            raise ApprovalRequiredError(f'{what} needs finite JSON values') from None
        if waiting:
            raise ApprovalRequiredError(
                f'{what} is already waiting for approval; end the turn',
            )
        if card is None:
            raise ApprovalRequiredError(
                f'{what} needs approval, and it is too long to show in full{too_long}',
            )
        proposal = ActionProposal(
            author_agent=scope.agent,
            agent=scope.agent,
            account=account,
            agent_run_id=scope.run_id,
            agent_run_claim=scope.run_claim,
            denied_tools=tuple(sorted(scope.denied_tools)),
            participants=scope.participants,
            tool_call=True,
            prompt=card,
            payload=payload,
            expires_in_s=APPROVAL_TTL,
        )
        [result] = await asyncio.gather(
            interactions.create(
                scope.channel,
                scope.chat,
                proposal,
                thread_key=scope.thread_key,
            ),
            return_exceptions=True,
        )
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            # NOTE: no card means no call
            self.logger.warning(
                'Could not send an approval request: %s',
                type(result).__name__,
            )
            sent = False
        else:
            _, sent = result
        if not sent:
            raise ApprovalRequiredError(
                f'{what} needs approval, and the request was not sent',
            )
        raise ApprovalRequiredError(
            f'{what} has not run: it waits for the person to approve it. '
            f'End the turn now. Once they approve, {again}.',
        )

    def _payload(
        self,
        call: ToolCall,
        identity: ToolIdentity,
        arguments: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        scope = call.scope
        server = self._server(call.tool, identity)
        supplied = dict[str, JsonValue]()
        for name in ('params', 'inject'):
            # NOTE: a TypedTool keeps its argument model under `params`, not values
            if isinstance(value := getattr(call.tool, name, None), dict):
                supplied[name] = value
        return dict[str, JsonValue](
            kind='tool_call',
            agent=scope.agent,
            channel=scope.channel,
            chat=scope.chat,
            # NOTE: left out when empty, so cards posted before topics can still be used
            **({'thread_key': scope.thread_key} if scope.thread_key else {}),
            memory_scope=scope.memory_scope,
            server=identity.server,
            tool=identity.tool,
            endpoint=server.url,
            config=_digest([server.digest, supplied]),
            schema=_digest(
                [
                    call.tool.schema(),
                    call.tool.description if identity.server is not None else None,
                ],
            ),
            arguments=arguments,
        )

    def _card(
        self,
        call: ToolCall,
        identity: ToolIdentity,
        arguments: dict[str, JsonValue],
    ) -> str | None:
        ceiling = self.policy().decide(*identify(call.name, call.tool))
        name = (
            identity.tool
            if identity.server is None
            else f'mcp__{identity.server}__{identity.tool}'
        )
        inject = getattr(call.tool, 'inject', None)
        defaults = getattr(call.tool, 'params', None)
        replaced = set(inject) if isinstance(inject, dict) else set[str]()
        fields = [
            (
                'Asked by',
                'huginn.yaml' if ceiling == 'ask' else 'a permission document',
            ),
            ('Agent', call.scope.agent),
            ('Server', self._host(call.tool, identity)),
            ('Tool', name),
        ]
        # NOTE: names only, since a value huginn.yaml sets may be a secret
        if configured := replaced | (
            set(defaults) - set(arguments) if isinstance(defaults, dict) else set()
        ):
            fields.append(('Set by huginn.yaml', ', '.join(sorted(configured))))
        return render(
            fields,
            'Arguments',
            {key: value for key, value in arguments.items() if key not in replaced},
        )

    def _server(self, tool: Tool, identity: ToolIdentity) -> ServerInfo:
        if tool.added_server is not None:
            return ServerInfo(*tool.added_server)
        return (
            ServerInfo() if identity.server is None else self.servers(identity.server)
        )

    def _host(self, tool: Tool, identity: ToolIdentity) -> str:
        server = identity.server
        if server is None:
            return 'built in'
        url = self._server(tool, identity).url
        if url is None:
            return f'{server} (local process)'
        parts = urlsplit(url)
        # NOTE: the path and query can carry a token, so the card names the host alone
        port = f':{parts.port}' if parts.port else ''
        added = ', added by the mcp document' if tool.added_server is not None else ''
        return f'{server} ({parts.hostname}{port}{added})'


def _digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, default=str, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()
